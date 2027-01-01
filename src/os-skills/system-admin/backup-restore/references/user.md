# 用户备份与恢复

适用范围：家目录、dotfiles、应用设置、SSH/GPG 密钥、个人数据。

---

## 常见备份目标

| 类别 | 典型路径 |
|---|---|
| 家目录 | `/home/用户名` |
| Shell 配置 | `~/.bashrc`、`~/.bash_profile`、`~/.profile` |
| SSH 密钥 | `~/.ssh/` |
| GPG 密钥 | `~/.gnupg/` |
| 应用配置 | `~/.config/`、`~/.local/share/` |
| Vim 配置 | `~/.vimrc`、`~/.vim/` |
| Git 配置 | `~/.gitconfig` |
| tmux 配置 | `~/.tmux.conf` |

---

## 安装必要工具

```bash
sudo yum install -y rsync gnupg2
```

---

## 备份方法

### 方法一：完整家目录归档

本示例和自动化用户备份脚本使用 GNU tar，按字面路径排除家目录顶层的缓存、回收站和下载目录。
归档同时记录 POSIX ACL 和 `user.*` 扩展属性，恢复时一并还原；备份端和恢复端都需要
支持 `--acls` 和 `--xattrs` 的 GNU tar，文件系统也要支持相应属性。旧归档没有记录的
属性无法在恢复时补回。
若 `HOME` 本身是符号链接，直接归档只会保存链接。请先核对目标目录和恢复路径，
再为本次备份指定实际目录。家目录内部的符号链接仍按链接保存。

```bash
set -euo pipefail
if [[ -n "${TAR_OPTIONS:-}" ]]; then
    echo "请先核对 TAR_OPTIONS，再为本次备份清空该变量" >&2
    exit 2
fi
HOME_DIR="$HOME"
while [[ "$HOME_DIR" == */ ]]; do
    HOME_DIR=${HOME_DIR%/}
done
if [[ ! -d "$HOME_DIR" || -L "$HOME_DIR" ]]; then
    echo "[FAIL] 请将 HOME 设为实际家目录" >&2
    exit 1
fi
USER="${USER:-$(id -un)}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
DEST="/backups/user"
BACKUP_FILE="${DEST}/home_${USER}_${TIMESTAMP}.tar.gz"
mkdir -p "$DEST"

# 归档含 SSH/GPG 密钥：先写入仅当前用户可读的临时文件，tar 成功后再原子重命名
umask 077
TMP_BACKUP=$(mktemp "${DEST}/.home_${USER}_${TIMESTAMP}.XXXXXX")
trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

# 排除缓存、回收站、下载目录（按需调整）
tar -czf "$TMP_BACKUP" --acls --xattrs --xattrs-include='user.*' \
    --no-unquote --anchored --no-wildcards \
    --exclude="$HOME_DIR/.cache" \
    --exclude="$HOME_DIR/.local/share/Trash" \
    --exclude="$HOME_DIR/Downloads" \
    -- "$HOME_DIR"

mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE"
TMP_BACKUP=""

echo "用户备份完成：$BACKUP_FILE"
echo "文件大小：$(du -sh "$BACKUP_FILE" | cut -f1)"
```

### 方法二：仅备份 dotfiles（轻量）

适合快速保存 Shell 配置和工具设置。请用要备份的账号运行。只跳过选择时还不存在的
可选项。若没有可备份的项目，或选中的文件在归档时消失、无法读取，保留原备份。
选中的项目本身是符号链接时，只保存链接。

```bash
(
    set -euo pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次备份清空该变量" >&2
        exit 2
    fi
    umask 077
    cd -- "${HOME:?请先核对家目录}" || exit 1

    # 先确认能查找嵌套配置，避免把权限错误当作文件不存在
    for dir in .ssh .config; do
        if [[ -d $dir && ! -x $dir ]]; then
            echo "无法访问配置目录 $dir" >&2
            exit 1
        fi
    done

    files=()
    for path in .bashrc .bash_profile .profile .vimrc .vim .tmux.conf .gitconfig .ssh/config .config/htop; do
        if [[ -e $path || -L $path ]]; then
            files+=("$path")
        fi
    done
    if (( ${#files[@]} == 0 )); then
        echo "没有可备份的 dotfiles" >&2
        exit 1
    fi

    DEST="/backups/dotfiles"
    mkdir -p "$DEST" || exit 1
    TIMESTAMP=$(date +%Y%m%d_%H%M%S) || exit 1
    BACKUP_FILE="${DEST}/dotfiles_${TIMESTAMP}.tar.gz"
    TMP_BACKUP=$(mktemp "${DEST}/.dotfiles_${TIMESTAMP}.XXXXXX") || exit 1
    trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

    # 在家目录内归档相对路径，读取失败时不要发布残缺的备份
    tar -czf "$TMP_BACKUP" --acls --xattrs --xattrs-include='user.*' -- "${files[@]}" || exit $?
    mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE" || exit 1
    TMP_BACKUP=""
    echo "dotfiles 备份完成：$BACKUP_FILE"
)
```

### 方法三：SSH 密钥备份

用要备份的账号运行，先确认 `~/.ssh` 指向要保存的目录。备份在临时目录中完成后才移到最终路径。同名备份已存在时保留原件，等时间戳变化后再试。

```bash
(
    set -euo pipefail
    umask 077
    : "${HOME:?请先核对家目录}"
    [[ -d "$HOME/.ssh" ]] || { echo "未找到 SSH 目录" >&2; exit 1; }
    DEST="/backups/ssh"
    mkdir -p "$DEST" || exit 1
    name="ssh_$(date +%Y%m%d_%H%M%S)" || exit 1
    stage=$(mktemp -d "$DEST/.ssh.XXXXXX") || exit 1
    trap 'rm -rf -- "$stage"' EXIT

    # 外层临时目录保持私有，内部保留各文件和子目录的权限
    cp -Rp -- "$HOME/.ssh/." "$stage/$name" || exit 1
    chmod 700 "$stage/$name" || exit 1

    # 目标是父目录。mv -n 跳过同名目录也可能返回成功
    if ! mv -n -- "$stage/$name" "$DEST/" || [[ -d "$stage/$name" ]]; then
        echo "无法保存备份，请检查目标路径或同名目录：$DEST/$name" >&2
        exit 1
    fi
    echo "SSH 密钥已备份到 $DEST/$name"
)
```

### 方法四：GPG 密钥导出

```bash
DEST="/backups/gpg"
mkdir -p "$DEST"

DATESTAMP=$(date +%Y%m%d)

# 导出公钥
gpg --export --armor > "${DEST}/gpg_public_${DATESTAMP}.asc"

# 导出私钥到仅当前用户可读的临时文件
PRIVATE_KEY="${DEST}/gpg_private_${DATESTAMP}.asc"
install -m 600 /dev/null "$PRIVATE_KEY"
gpg --export-secret-keys --armor > "$PRIVATE_KEY"

# 加密成功后才删除明文；取消输入口令也算失败
if [ ! -s "$PRIVATE_KEY" ]; then
    rm -f "$PRIVATE_KEY"
    echo "[FAIL] 没有导出任何私钥" >&2
elif gpg --symmetric --cipher-algo AES256 "$PRIVATE_KEY"; then
    rm -f "$PRIVATE_KEY"
    echo "GPG 密钥已导出，私钥已加密保存"
else
    echo "[FAIL] 私钥加密失败，明文保留在 $PRIVATE_KEY，请重新加密后再删除" >&2
fi
```

### 方法五：rsync 同步到远程服务器

用要备份的账号运行，先核实 `HOME` 和源主机名。将 `BACKUP_REMOTE` 设为已确认的
SSH 目标（例如 `backup_user@backup.example.org`）。家目录可能包含私钥，请使用
加密存储，并预先在备份端准备仅供该账号使用的私有目录
`/backup/home-by-user/<源主机名>/<用户名>/`。同名主机请先分配不同的备份路径。

```bash
(
    set -euo pipefail
    : "${BACKUP_REMOTE:?请先设置备份目标}" "${HOME:?请先核对家目录}"
    host=$(hostname) || exit "$?"
    owner=$(id -un) || exit "$?"
    for part in "$host" "$owner" "$BACKUP_REMOTE"; do
        if [[ ! $part =~ ^[[:alnum:]_][[:alnum:]_.@-]*$ ]]; then
            echo "请核对主机名、用户名和备份目标" >&2
            exit 1
        fi
    done
    if [[ $HOME != /* || ! -d $HOME || $HOME -ef / ]]; then
        echo "请核对家目录路径" >&2
        exit 1
    fi

    target="$BACKUP_REMOTE:/backup/home-by-user/$host/$owner/home/"
    args=(-avz --exclude='.cache' --exclude='.local/share/Trash' -- "$HOME/" "$target")
    printf '预览同步：%s/ → %s\n' "$HOME" "$target"
    rsync --dry-run "${args[@]}" || exit "$?"
    printf '确认同步以上内容？输入 yes 继续：'
    IFS= read -r answer || exit 1
    [[ $answer == yes ]] || exit 1
    rsync "${args[@]}"
)
```

确认后会更新目标中同名的文件。同步完成后，请从该账号的 `home/` 子目录取回样本核对。
旧版按主机名共用的 `/backup/home/<源主机名>/` 可能混有多个账号的文件，请单独核实归属。

---

## 软件包列表备份

在使用 DNF 4 的系统上，保留已安装的软件包版本供核对，另存一份用于重装的包名和架构。
`dnf history userinstalled` 的输出含版本和发行号，仓库更新后可能找不到旧版本。
`repoquery --userinstalled` 也会列出通过软件组等方式安装的包。

```bash
(
    set -euo pipefail
    umask 077
    dest=/backups/user
    mkdir -p "$dest"
    stamp=$(date +%Y%m%d)
    tmp=$(mktemp -d "$dest/.packages.XXXXXX")
    trap 'rm -f -- "$tmp/list" "$tmp/specs"; rmdir -- "$tmp"' EXIT

    # 两次查询都成功后再替换旧清单。恢复清单每行一个「包名.架构」。
    dnf list installed > "$tmp/list"
    dnf -q repoquery --userinstalled --qf '%{name}.%{arch}' | LC_ALL=C sort -u > "$tmp/specs"
    mv -T -- "$tmp/list" "$dest/packages_$stamp.txt"
    mv -T -- "$tmp/specs" "$dest/package_specs_$stamp.txt"
)
```

恢复时请选用实际备份日期的 `package_specs_*.txt`，先核对清单、系统架构和已启用的仓库。
旧的 `packages_manual_*.txt` 含表头和版本号，不能直接代入。确认 DNF 列出的版本和依赖后再安装。

```bash
(
    set -eu
    mapfile -t packages < /backups/user/package_specs_20240315.txt
    if (( ${#packages[@]} )); then
        sudo dnf --setopt=assumeyes=False install -- "${packages[@]}"
    fi
)
```

---

## 恢复

### 从完整家目录归档恢复

第一步：完整读取归档，并解压到全新的暂存目录。暂存目录仅当前用户可访问，需有空间容纳解压后的全部文件。失败时家目录不变。

```bash
(
    set -o pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次恢复清空该变量" >&2
        exit 2
    fi
    BACKUP="/backups/user/home_alice_20240315_143022.tar.gz"
    RESTORE_TO="/backups/restore"
    stage=""
    trap '[ -z "$stage" ] || rm -rf -- "$stage"' EXIT

    # 完整校验归档，只显示前 30 项
    [ -s "$BACKUP" ] || { echo "归档不存在或为空：$BACKUP" >&2; exit 1; }
    tar -tzf "$BACKUP" | LC_ALL=C awk 'NR <= 30 { print } END { if (!NR) exit 1 }' || {
        echo "归档校验失败或没有可恢复的条目" >&2
        exit 1
    }

    mkdir -p -- "$RESTORE_TO" || exit 1
    stage=$(mktemp -d "$RESTORE_TO/home.XXXXXX") || exit 1
    tar -xzf "$BACKUP" --acls --xattrs --xattrs-include='user.*' -C "$stage" || exit 1

    printf '已解压到暂存目录：%s\n' "$stage"
    stage=""
)
```

第二步：核对暂存目录。只需要部分文件时，从中复制即可。确认要覆盖原始路径的现有文件后，再运行：

```bash
(
    set -o pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次恢复清空该变量" >&2
        exit 2
    fi
    BACKUP="/backups/user/home_alice_20240315_143022.tar.gz"
    [ -s "$BACKUP" ] && tar -tzf "$BACKUP" | LC_ALL=C awk 'END { if (!NR) exit 1 }' || {
        echo "归档校验失败或没有可恢复的条目，未改动现有文件" >&2
        exit 1
    }
    tar -xzf "$BACKUP" --acls --xattrs --xattrs-include='user.*' -C / || {
        echo "恢复未完成，部分文件可能已被覆盖。排除故障后请重新运行" >&2
        exit 1
    }
    echo "已恢复到原始路径"
)
```

暂存目录含有密钥等个人数据，确认恢复无误后请删除。

### 从 dotfiles 备份恢复

以下命令会覆盖家目录中的同名文件。归档须先完整读取，并成功解压到临时目录，之后才会改动家目录。

```bash
(
    set -o pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次恢复清空该变量" >&2
        exit 2
    fi
    BACKUP="/backups/dotfiles/dotfiles_20240315_143022.tar.gz"
    stage=""
    trap '[ -z "$stage" ] || rm -rf -- "$stage"' EXIT

    # 预览内容，确认路径形式
    [ -s "$BACKUP" ] || { echo "归档不存在或为空：$BACKUP" >&2; exit 1; }
    tar -tzf "$BACKUP" | LC_ALL=C awk '{ print } END { if (!NR) exit 1 }' || {
        echo "归档校验失败或没有可恢复的条目" >&2
        exit 1
    }
    stage=$(mktemp -d) || exit 1
    tar -xzf "$BACKUP" --acls --xattrs --xattrs-include='user.*' -C "$stage" || exit 1

    # 路径为 .bashrc 等相对家目录的形式
    tar -xzf "$BACKUP" --acls --xattrs --xattrs-include='user.*' -C ~ || {
        echo "恢复未完成，部分文件可能已被覆盖。排除故障后请重新运行" >&2
        exit 1
    }
) &&
# 恢复成功后重新加载 Shell 配置
source ~/.bashrc
```

> 旧归档的路径以 `home/用户名/` 或 `root/` 开头，应把上面最后一次解压的 `-C ~` 改为 `-C /`，恢复到原用户的家目录。解压到 `~` 只会得到 `~/home/用户名/`，原配置不变。

### SSH 密钥恢复

```bash
BACKUP_DIR="/backups/ssh/ssh_20240315_143022"

# 先保留当前的 .ssh，便于回退
[ ! -d ~/.ssh ] || cp -rp ~/.ssh ~/.ssh.bak_$(date +%Y%m%d_%H%M%S)

# 末尾的 /. 表示复制目录内容；否则 ~/.ssh 已存在时，备份会变成它的子目录
mkdir -p ~/.ssh
cp -rpf "$BACKUP_DIR"/. ~/.ssh/

# SSH 对权限要求严格，必须设置正确否则会拒绝使用密钥
chmod 700 ~/.ssh
chmod 600 ~/.ssh/id_* ~/.ssh/authorized_keys 2>/dev/null
chmod 644 ~/.ssh/*.pub 2>/dev/null
chmod 600 ~/.ssh/config 2>/dev/null

# 验证密钥
ssh-add -l
```

### GPG 密钥恢复

```bash
# 如果私钥已加密，先解密
gpg --output gpg_private.asc --decrypt /backups/gpg/gpg_private_20240315.asc.gpg

# 导入公钥和私钥
gpg --import /backups/gpg/gpg_public_20240315.asc
gpg --import gpg_private.asc

# 验证导入结果
gpg --list-secret-keys

# 清理临时解密文件
rm -f gpg_private.asc
```

---

## 自动化用户备份脚本

请确认 `USER` 与 `HOME` 对应同一用户。新归档通过校验并发布后，脚本只清理目标目录第一层中按当前用户名命名、符合 `home_用户名_YYYYMMDD_HHMMSS.tar.gz` 格式且满足 `-mtime +30` 的普通文件。同名规则也适用于手动备份。需要长期保留的归档请放到单独的子目录。

本任务生成可独立恢复的全量备份。若 `TAR_OPTIONS` 非空，脚本会在创建归档和清理旧备份前停止。请先核对其中的排除规则，将需要保留的规则写入下方命令，再仅为本任务清空该变量。

```bash
#!/bin/bash
set -euo pipefail

fail() {
    printf '[FAIL] %s\n' "$2" >&2
    exit "$1"
}
trap 'fail "$?" "用户备份在第 $LINENO 行失败"' ERR

# A directory-only or incremental archive can still pass tar -t.
if [[ -n "${TAR_OPTIONS:-}" ]]; then
    fail 2 "检测到 TAR_OPTIONS，请核对备份范围并清空本任务的 TAR_OPTIONS"
fi

verify_archive() {
    local members
    [[ -f "$1" && -s "$1" ]] || return 1
    # A valid gzip file can hold a tar archive with no members.
    members=$(tar -tzf "$1" | wc -l) || return $?
    (( members > 0 ))
}

rotate_backups() {
    local account day clock
    # Match the account literally in the find pattern, even for names like dev[1].
    account=${USER//\\/\\\\}
    account=${account//\*/\\*}
    account=${account//\?/\\?}
    account=${account//\[/\\[}
    day='[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
    clock='[0-9][0-9][0-9][0-9][0-9][0-9]'
    LC_ALL=C find "$DEST" -maxdepth 1 -type f \
        -name "home_${account}_${day}_${clock}.tar.gz" \
        -mtime +"${KEEP_DAYS}" -delete \
        || fail "$?" "清理旧备份失败（$DEST）"
}

HOME_DIR="$HOME"
while [[ "$HOME_DIR" == */ ]]; do
    HOME_DIR=${HOME_DIR%/}
done
if [[ ! -d "$HOME_DIR" || -L "$HOME_DIR" ]]; then
    fail 1 "请将 HOME 设为实际家目录"
fi

DEST="/backups/user"
KEEP_DAYS=30
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="${DEST}/home_${USER}_${TIMESTAMP}.tar.gz"

mkdir -p "$DEST"

umask 077
TMP_BACKUP=$(mktemp "${DEST}/.home_${USER}_${TIMESTAMP}.XXXXXX")
trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

tar -czf "$TMP_BACKUP" --acls --xattrs --xattrs-include='user.*' \
    --no-unquote --anchored --no-wildcards \
    --exclude="$HOME_DIR/.cache" \
    --exclude="$HOME_DIR/.local/share/Trash" \
    --exclude="$HOME_DIR/Downloads" \
    -- "$HOME_DIR" \
    || fail "$?" "创建归档失败（$BACKUP_FILE）"

verify_archive "$TMP_BACKUP" \
    || fail "$?" "归档校验失败，已保留旧备份（$BACKUP_FILE）"

mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE"
TMP_BACKUP=""

rotate_backups
echo "[OK] 用户备份成功：$(du -sh "$BACKUP_FILE" | cut -f1)"
echo "已清理 ${KEEP_DAYS} 天前的当前用户备份"
```

加入定时任务：

```bash
crontab -e
# 每天凌晨 1 点执行用户备份
0 1 * * * /path/to/user_backup.sh >> /var/log/user_backup.log 2>&1
```

---

## 安全提示

- SSH 私钥和 GPG 私钥**只能存放在加密存储中**，绝不能明文上传到云端
- 恢复密钥文件后立即用 `chmod 600` 设置正确权限
- 建议对备份文件所在目录设置访问限制：`chmod 700 /backups/user`
