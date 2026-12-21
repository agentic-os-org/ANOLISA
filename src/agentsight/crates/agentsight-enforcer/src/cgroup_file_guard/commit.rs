//! 完整规则准备和单记录切换；历史有效代际不在提交路径回收。
use super::{
    CgroupCommit, CgroupFileGuard, GuardError, MAX_CGROUP_RULES, ResolvedFilePolicy, bpf_error,
    file_key, inspect_file_objects,
};
use libbpf_rs::MapFlags;
use std::collections::BTreeMap;
use uuid::Uuid;

impl CgroupFileGuard {
    /// 提交文件视图提供者的完整解析结果；包括运行时目录边界而非静态枚举。
    pub fn apply_resolved(
        &mut self,
        id: Uuid,
        expected: u32,
        resolved: ResolvedFilePolicy,
    ) -> Result<CgroupCommit, GuardError> {
        let binding = self.bindings.get(&id).ok_or(GuardError::NotFound)?;
        binding.registration.check_live()?;
        if resolved.view_generation != binding.registration.target.file_view_generation {
            return Err(GuardError::InvalidFile("file view generation mismatch"));
        }
        let retained = self
            .bindings
            .values()
            .map(|binding| binding.held_files.len())
            .sum::<usize>();
        let incoming = resolved.entries.len()
            + resolved.boundaries.len()
            + resolved.names.len()
            + resolved.held.len();
        if retained.saturating_add(incoming) > MAX_CGROUP_RULES {
            return Err(GuardError::Capacity(
                "retained file and directory references",
            ));
        }
        let transaction_id = resolved.transaction_id;
        if transaction_id.is_nil() {
            return Err(GuardError::InvalidFile("nil transaction identity"));
        }
        let files = resolved.entries;
        if binding.generation != expected {
            return Err(GuardError::StaleGeneration);
        }
        let generation = expected
            .checked_add(1)
            .ok_or(GuardError::Capacity("generation"))?;
        if files.is_empty() && resolved.boundaries.is_empty() {
            return Err(GuardError::InvalidFile("empty policy"));
        }
        let objects: Vec<_> = files
            .iter()
            .map(|entry| &entry.file)
            .chain(resolved.boundaries.iter().map(|entry| &entry.file))
            .chain(resolved.names.iter().map(|entry| &entry.parent))
            .collect();
        let identities = inspect_file_objects(&objects)?;
        let mut staged = BTreeMap::new();
        for (index, protection) in files.iter().enumerate() {
            let key = file_key(identities[index], binding.domain, generation);
            *staged.entry(key).or_insert(0_u32) |= protection.mask;
        }
        let mut tree_masks = [0_u64; 3];
        let mut staged_trees = BTreeMap::new();
        for (index, boundary) in resolved.boundaries.iter().enumerate() {
            let key = file_key(identities[files.len() + index], binding.domain, generation);
            let bits = staged_trees.entry(key).or_insert([0_u64; 3]);
            let bit = 1_u64 << boundary.target;
            if boundary.mask == 8 {
                bits[2] |= bit;
            } else if boundary.exclusion {
                bits[1] |= bit;
            } else {
                bits[0] |= bit;
                for (index, mask) in tree_masks.iter_mut().enumerate() {
                    if boundary.mask & (1 << index) != 0 {
                        *mask |= bit;
                    }
                }
            }
        }
        let mut staged_names = BTreeMap::new();
        for (index, entry) in resolved.names.iter().enumerate() {
            let mut key = file_key(
                identities[files.len() + resolved.boundaries.len() + index],
                binding.domain,
                generation,
            );
            key.extend((entry.name.len() as u32).to_ne_bytes());
            key.extend(&entry.name);
            key.resize(288, 0);
            *staged_names.entry(key).or_insert(0_u64) |= 1_u64 << entry.target;
        }
        if self.used_rules + staged.len() + staged_trees.len() + staged_names.len()
            > MAX_CGROUP_RULES
        {
            return Err(GuardError::Capacity("rules including retained generations"));
        }
        let root_id = binding.registration.target.cgroup_id.get();
        let domain = binding.domain;
        // 只清理本次从未激活的代际，失败保留旧规则与引用。
        for (key, mask) in staged {
            if let Err(error) =
                self.map("rules")?
                    .update(&key, &mask.to_ne_bytes(), MapFlags::NO_EXIST)
            {
                self.remove_inactive(domain, generation);
                return Err(bpf_error(error));
            }
            self.used_rules += 1;
        }
        for (key, bits) in staged_trees {
            let mut bytes = bits[0].to_ne_bytes().to_vec();
            bytes.extend(bits[1].to_ne_bytes());
            bytes.extend(bits[2].to_ne_bytes());
            if let Err(error) = self.map("trees")?.update(&key, &bytes, MapFlags::NO_EXIST) {
                self.remove_inactive(domain, generation);
                return Err(bpf_error(error));
            }
            self.used_rules += 1;
        }
        for (key, bits) in staged_names {
            if let Err(error) =
                self.map("names")?
                    .update(&key, &bits.to_ne_bytes(), MapFlags::NO_EXIST)
            {
                self.remove_inactive(domain, generation);
                return Err(bpf_error(error));
            }
            self.used_rules += 1;
        }
        let mut value = domain.to_ne_bytes().to_vec();
        value.extend(generation.to_ne_bytes());
        for mask in tree_masks {
            value.extend(mask.to_ne_bytes());
        }
        value.extend(transaction_id.as_bytes());
        if let Err(error) = binding.registration.check_observed_live() {
            self.remove_inactive(domain, generation);
            return Err(error);
        }
        if let Err(error) =
            self.map("cg_active")?
                .update(&root_id.to_ne_bytes(), &value, MapFlags::ANY)
        {
            self.remove_inactive(domain, generation);
            return Err(bpf_error(error));
        }
        let binding = self.bindings.get_mut(&id).ok_or(GuardError::NotFound)?;
        binding.generation = generation;
        binding.transaction_id = transaction_id;
        binding.active = true;
        binding
            .held_files
            .extend(files.into_iter().map(|value| value.file));
        binding
            .held_files
            .extend(resolved.boundaries.into_iter().map(|value| value.file));
        binding
            .held_files
            .extend(resolved.names.into_iter().map(|entry| entry.parent));
        binding.held_files.extend(resolved.held);
        Ok(CgroupCommit {
            registration_id: id,
            generation,
            transaction_id,
        })
    }
}
