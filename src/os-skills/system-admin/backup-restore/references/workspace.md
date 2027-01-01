# 工作区备份与恢复

适用范围：项目目录、源代码、数据库、工作环境内的配置文件。

---

## 安装必要工具

```bash
sudo yum install -y rsync mysql git
```

---

## 备份方法

### 方法一：压缩归档（tar + gzip）

适合：一次性快照、方便传输

两种 tar 示例都需要项目目录的实际路径。若 `current` 是指向发布目录的符号链接，
请先确认目标，再将 `SOURCE` 设为该目录。直接打包链接只会保存链接本身。
项目内部的符号链接仍按链接保存，排除规则只针对项目内的条目。

```bash
#!/bin/bash
set -euo pipefail
if [[ -n "${TAR_OPTIONS:-}" ]]; then
    echo "请先核对 TAR_OPTIONS，再为本次备份清空该变量" >&2
    exit 2
fi

TIMESTAMP=$(date +%Y%m%d_%H%M%S)
SOURCE="/path/to/project"
DEST="/path/to/backups"
BACKUP_FILE="${DEST}/workspace_${TIMESTAMP}.tar.gz"

PARENT=$(dirname -- "$SOURCE")
PROJECT=$(basename -- "$SOURCE")
if [[ ! -d "$PARENT/$PROJECT" || -L "$PARENT/$PROJECT" ]]; then
    echo "[FAIL] 请将 SOURCE 设为实际项目目录" >&2
    exit 1
fi
mkdir -p "$DEST"

umask 077
TMP_BACKUP=$(mktemp "${DEST}/.workspace_${TIMESTAMP}.XXXXXX")
trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

# 排除依赖目录(node_modules/vendor)、缓存(__pycache__)、日志、Git 历史
tar -czf "$TMP_BACKUP" \
    --exclude='*/node_modules' \
    --exclude='*/vendor' \
    --exclude='*/__pycache__' \
    --exclude='*/*.log' \
    --exclude='*/.git' \
    -C "$PARENT" -- "$PROJECT"

mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE"
TMP_BACKUP=""

echo "备份完成：$BACKUP_FILE"
echo "文件大小：$(du -sh "$BACKUP_FILE" | cut -f1)"
```

### 方法二：rsync 增量同步

适合：需要按时间点恢复完整项目的本地备份。先暂停写入，将备份目录放在项目之外。首次保留 `PREVIOUS` 为空，后续可填入上次成功输出的绝对路径。使用 `--link-dest` 时，新旧快照须位于支持硬链接的同一文件系统。未变的文件共享数据，切勿直接编辑快照或在其中构建项目。`--checksum` 会读取文件内容，以识别大小和修改时间都相同的改动。

```bash
(
    set -eu
    SOURCE="/path/to/project"
    DEST="/backups/snapshots"
    PREVIOUS=""
    options=(-a --checksum --exclude=node_modules --exclude=__pycache__)
    if [[ -n "$PREVIOUS" ]]; then
        [[ "$PREVIOUS" = /* && -d "$PREVIOUS" ]] || { echo "上次快照路径无效" >&2; exit 1; }
        options+=(--link-dest="$PREVIOUS")
    fi
    mkdir -p "$DEST"
    run=$(mktemp -d "$DEST/$(date +%Y%m%d_%H%M%S).XXXXXX")
    rsync "${options[@]}" -- "$SOURCE/" "$run/partial/"
    mv -T -- "$run/partial" "$run/tree"
    printf '%s\n' "$run/tree"
)
```

### 方法三：Git Bundle（代码仓库）

适合：将完整 Git 历史打包为单个可移植文件

要让恢复命令自动检出工作区，备份时 `HEAD` 必须指向已有提交，处于分离状态（detached HEAD）也可以。如果当前分支尚无提交，脚本会在创建备份前停止。

`git bundle verify` 只检查文件头和所需的先决提交，不读取对象数据，截断的文件也能通过。下面先把 bundle 克隆到临时仓库，确认历史完整且引用与源仓库一致，再发布备份。任一步失败都会返回非零状态，不留下新备份。备份期间不要更新源仓库，`DEST` 使用绝对路径，并留出约三倍于 bundle 的空间。浅克隆缺少历史，须先运行 `git fetch --unshallow`。

```bash
(
    umask 077
    REPO="/path/to/repo"
    DEST="/backups"
    BUNDLE_FILE="$DEST/repo_$(date +%Y%m%d_%H%M%S).bundle"
    git -C "$REPO" show-ref --verify --quiet HEAD || {
        echo "源仓库没有可检出的 HEAD，停止备份" >&2
        exit 1
    }
    mkdir -p -- "$DEST" || exit 1
    work=$(mktemp -d "$DEST/.repo_bundle.XXXXXX") || exit 1
    trap 'rm -rf -- "$work"' EXIT

    # 创建包含所有分支和标签的 bundle 文件
    git -C "$REPO" bundle create "$work/repo.bundle" --all || exit 1

    # 实际恢复一次，检查历史和引用
    git clone --quiet --mirror -- "$work/repo.bundle" "$work/check.git" || exit 1
    git -C "$work/check.git" fsck --connectivity-only --no-dangling || exit 1
    git -C "$REPO" show-ref --head > "$work/source.refs" || exit 1
    git -C "$work/check.git" show-ref --head > "$work/restored.refs" || exit 1
    cmp -- "$work/source.refs" "$work/restored.refs" || exit 1

    mv -fT -- "$work/repo.bundle" "$BUNDLE_FILE" || exit 1
    printf '备份完成：%s\n' "$BUNDLE_FILE"
)
```

---

## 数据库备份

以下压缩示例从 `backup-restore` 技能目录运行，需安装对应数据库客户端、Bash、gzip、GNU coreutils 和 util-linux（提供 `setsid`）。`scripts/dump_sql_gzip.sh` 在目标目录内写入临时文件，导出和压缩都成功后才用硬链接发布权限为 `0600` 的归档；收到 `HUP`/`INT`/`TERM` 中断信号时会立即终止并等待活动的导出与 `gzip` 进程退出，若阶段或其子进程忽略 `TERM` 则在宽限期（默认 5 秒，可用正整数 `TERM_GRACE_SECONDS` 覆盖；空值或非正整数在开始导出前以状态码 `2` 退出）后向阶段进程组发送 `KILL`，即使阶段主进程先退出也会清理残留子进程，删除临时文件且不发布归档，并以 `129`/`130`/`143` 退出。各阶段在独立会话/进程组中运行（优先使用 util-linux `setsid`，不可用时回退到 `set -m` 进程组）；使用 `setsid` 时，在终端中运行导出阶段的标准输入保持为调用方终端，`mysqldump -p` 等交互式密码提示仍可使用，非交互环境请使用密码文件或环境变量。文件系统须支持硬链接；若同名文件已存在，命令失败并保留原文件。请检查退出状态，不能仅凭 gzip 文件可解压判断导出完整。

导出脚本退出后，它启动的子进程可能仍在向 `gzip` 写入数据。正常备份会等待这些数据写完。若在此期间中断备份，脚本会一并终止留在原进程组内的子进程。自行切换到其他进程组的后台任务不在清理范围内。

导出命令须将数据写到标准输出。发布前，脚本会完整解压一次并统计字节数，不落盘未压缩的数据。若 gzip 校验失败或解压结果为 0 字节，脚本会删除临时文件并返回失败，下面的 MySQL 恢复示例也会停止。非空归档仍需验证数据范围和可恢复性。

校验大归档时也可以向脚本发送 `HUP`、`INT` 或 `TERM` 来取消备份。脚本会停止解压和计数进程，按相同的宽限期清理临时文件，不发布归档。

### MySQL / MariaDB

> 以下为基础示例。涉及一致性语义（`--single-transaction` 与 FTWRL 的
> 交互）、binlog 位点、GTID 或高危确认流程时，以 `mysql-admin` 技能
> （`devops/mysql-admin`）的规则为准。

```bash
DB_NAME="myapp"
DB_USER="root"
DEST="/backups/db"
mkdir -p "$DEST"

# 先备份单个数据库，成功后再备份所有数据库
bash scripts/dump_sql_gzip.sh "${DEST}/mysql_${DB_NAME}_$(date +%Y%m%d_%H%M%S).sql.gz" \
    mysqldump -u "$DB_USER" -p "$DB_NAME" &&
bash scripts/dump_sql_gzip.sh "${DEST}/mysql_all_$(date +%Y%m%d_%H%M%S).sql.gz" \
    mysqldump -u root -p --all-databases
```

### SQLite

将 `SOURCE` 设为已初始化数据库的绝对路径。用支持 `-readonly` 的 SQLite
客户端只读打开源库，避免路径拼错时创建空库。`.backup` 会包含已提交到 WAL
的数据，但也可能复制损坏的数据页。发布前对快照运行
[`PRAGMA quick_check`](https://sqlite.org/pragma.html#pragma_quick_check)，
这会额外读取一次快照，不能替代恢复演练。

备份期间请勿让其他进程打开或写入同名目标库。校验通过后，若目标旁还有
`-wal`、`-shm` 或 `-journal` 文件，脚本会停止并保留原文件，避免新快照
[误用旧库的日志](https://sqlite.org/howtocorrupt.html#mispairing_database_files_and_hot_journals)。
请换用新的备份目录或时间戳重试，勿手动删除这些文件。没有上述文件时，仍可替换同一秒的旧备份。

```bash
(
    set -eu
    umask 077
    SOURCE="/path/to/database.db"
    DEST="/backups/db"
    [[ "$SOURCE" = /* && -f "$SOURCE" && -s "$SOURCE" ]] || {
        echo "请指定非空 SQLite 数据库文件的绝对路径" >&2
        exit 1
    }
    # 只把生成的临时文件名传给 .backup，以免目录名中的引号影响解析。
    mkdir -p -- "$DEST" && cd -- "$DEST" || exit 1
    BACKUP_FILE="sqlite_$(date +%Y%m%d_%H%M%S).db" || exit 1
    TMP_BACKUP=$(mktemp .sqlite_XXXXXXXX) || exit 1
    trap 'rm -f -- "$TMP_BACKUP" "$TMP_BACKUP-journal" "$TMP_BACKUP-wal" "$TMP_BACKUP-shm"' EXIT
    sqlite3 -batch -bail -init /dev/null -readonly "$SOURCE" ".backup $TMP_BACKUP" || exit 1
    check=$(sqlite3 -batch -bail -init /dev/null -readonly "$TMP_BACKUP" 'PRAGMA quick_check;') || exit 1
    [[ "$check" = ok ]] || { echo "SQLite 快照校验失败" >&2; exit 1; }
    for suffix in -wal -shm -journal; do
        sidecar="$BACKUP_FILE$suffix"
        if [[ -e "$sidecar" || -L "$sidecar" ]]; then
            printf '目标库仍有配套文件 %s，请换用新的备份路径\n' "$sidecar" >&2
            exit 1
        fi
    done
    mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE" || exit 1
    printf '%s/%s\n' "$PWD" "$BACKUP_FILE"
)
```

### PostgreSQL

```bash
DEST="/backups/db"
mkdir -p "$DEST"

# 先备份单个数据库，成功后再备份所有数据库
bash scripts/dump_sql_gzip.sh "${DEST}/pg_myapp_$(date +%Y%m%d_%H%M%S).sql.gz" \
    pg_dump -U postgres myapp &&
bash scripts/dump_sql_gzip.sh "${DEST}/pg_all_$(date +%Y%m%d_%H%M%S).sql.gz" \
    pg_dumpall -U postgres
```

---

## 恢复

### 从 tar 归档恢复

先完整读取归档，再解压到 `RESTORE_TO` 下的全新目录，不覆盖已有文件。任一步失败都会返回非零状态，并删除未完成的目录。核对内容后再切换工作区。

```bash
(
    set -o pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次恢复清空该变量" >&2
        exit 2
    fi
    BACKUP="/backups/workspace_20240315_143022.tar.gz"
    RESTORE_TO="/path/to/restore"
    stage=""
    trap '[ -z "$stage" ] || rm -rf -- "$stage"' EXIT

    # 第一步：读完整个列表，确认有可恢复的条目，只显示前 20 项
    [ -s "$BACKUP" ] || { echo "归档不存在或为空：$BACKUP" >&2; exit 1; }
    tar -tzf "$BACKUP" | LC_ALL=C awk 'NR <= 20 { print } END { if (!NR) exit 1 }' || {
        echo "归档校验失败或没有可恢复的条目" >&2
        exit 1
    }

    # 第二步：解压到全新目录
    mkdir -p -- "$RESTORE_TO" || exit 1
    stage=$(mktemp -d "$RESTORE_TO/workspace.XXXXXX") || exit 1
    tar -xzf "$BACKUP" -C "$stage" || exit 1

    printf '已恢复到：%s\n' "$stage"
    stage=""
)
```

### 从 rsync 备份恢复

将 `SNAPSHOT` 设为所选备份成功时输出的 `.../tree` 绝对路径。跳过失败时留下的 `partial` 目录。恢复到全新的目录，核对内容后再切换工作区。

```bash
(
    set -eu
    SNAPSHOT=""
    [[ "$SNAPSHOT" = /* && -d "$SNAPSHOT" ]] || { echo "请指定完整快照" >&2; exit 1; }
    DEST="/path/to/restore"
    mkdir -p "$DEST"
    target=$(mktemp -d "$DEST/workspace.XXXXXX")
    rsync -a -- "$SNAPSHOT/" "$target/"
    printf '%s\n' "$target"
)
```

旧版备份可将 `SNAPSHOT` 设为 `/backups/current` 恢复最新同步。旧的 `--backup-dir` 日期目录仅保存被替换或删除的旧文件，适合单独找回文件。它会遗漏未变的文件，叠加到最新副本上也会保留后来新增的文件，同日多次同步还可能覆盖旧版本，因此无法据此还原完整的历史时间点。

### 从 Git Bundle 恢复

恢复到不存在的目录。旧备份可能只有标签，克隆成功后工作区仍为空。因此克隆后会检查历史并确认已检出提交，再修改远程地址。失败时不要使用该目录。

```bash
(
    BUNDLE_FILE="/backups/repo_20240315_143022.bundle"
    RESTORE_TO="/path/to/restored-repo"
    REMOTE_URL=""    # 原始远程地址，没有则留空

    # 从 bundle 克隆仓库
    git clone -- "$BUNDLE_FILE" "$RESTORE_TO" || exit 1
    git -C "$RESTORE_TO" fsck --connectivity-only --no-dangling || exit 1
    git -C "$RESTORE_TO" show-ref --verify --quiet HEAD || {
        echo "未检出任何提交，停止恢复" >&2
        exit 1
    }

    # 修复远程地址（bundle 克隆后 origin 指向 bundle 文件）
    if [ -n "$REMOTE_URL" ]; then
        git -C "$RESTORE_TO" remote set-url origin "$REMOTE_URL" || exit 1
    fi
    printf '已恢复到：%s\n' "$RESTORE_TO"
)
```

### MySQL / MariaDB 恢复

恢复前先完整解压并统计字节数。若解压失败或结果为 0 字节，命令会在备份当前数据库前停止。非空归档仍需核对内容。

> 以下为基础示例。恢复前的完整性校验、目标确认与回滚准备等
> 高危流程，以 `mysql-admin` 技能（`devops/mysql-admin`）的
> 安全检查清单为准。

```bash
# 从 backup-restore 技能目录运行，确认目标数据库和备份文件后再执行
(
    set -o pipefail
    DEST="/backups/db"
    SOURCE="$DEST/mysql_myapp_20240315.sql.gz"
    : "${DB_NAME:?请先设置并确认目标数据库 DB_NAME}"
    bytes=$(gzip -dc -- "$SOURCE" | wc -c) || exit 1
    (( bytes > 0 )) || { echo "SQL 备份解压后为空，停止恢复" >&2; exit 1; }
    # 恢复前先备份当前数据库。导出为空或归档校验、发布失败时停止。
    bash scripts/dump_sql_gzip.sh "$DEST/pre_restore_$(date +%Y%m%d_%H%M%S).sql.gz" \
        mysqldump -u root -p "$DB_NAME" || exit 1
    gunzip -c -- "$SOURCE" | mysql -u root -p "$DB_NAME"
)
```

### PostgreSQL 恢复

按归档类型选一种方式。两种方式都会在连接数据库前完整解压并统计字节数。若解压失败、结果为 0 字节或恢复时任一条 SQL 出错，命令停止并返回非零状态，此时不要当作已恢复。目标服务器和 `psql` 的版本不要低于导出时的版本。

#### 单个数据库

用于 `pg_dump` 生成的归档。恢复到新建的空库，核对数据后再切换应用。若 `DB_NAME` 已存在，`createdb` 会失败，原库不变。归档中用到的角色须事先存在。SQL 在同一事务中执行，出错时回滚，只留下空库，确认后删除即可重试。

```bash
(
    set -o pipefail
    SOURCE="/backups/db/pg_myapp_20240315_143022.sql.gz"
    : "${DB_NAME:?请先设置新数据库名 DB_NAME}"
    bytes=$(gzip -dc -- "$SOURCE" | wc -c) || exit 1
    (( bytes > 0 )) || { echo "SQL 备份解压后为空，停止恢复" >&2; exit 1; }
    createdb -U postgres -T template0 -- "$DB_NAME" || exit 1
    gunzip -c -- "$SOURCE" \
        | psql -X -v ON_ERROR_STOP=1 --single-transaction -U postgres -d "$DB_NAME" -f -
)
```

#### 所有数据库

用于 `pg_dumpall` 生成的归档。只恢复到新初始化的空集群，用 `PGHOST` 和 `PGPORT` 指定目标。集群中已有其他数据库或角色时，命令在写入前停止。归档总会创建新集群自带的 `postgres` 角色，下面跳过这一条，否则会报错停止。整库恢复无法放进一个事务，失败后请重新初始化空集群再试。

```bash
(
    set -o pipefail
    SOURCE="/backups/db/pg_all_20240315_143022.sql.gz"
    bytes=$(gzip -dc -- "$SOURCE" | wc -c) || exit 1
    (( bytes > 0 )) || { echo "SQL 备份解压后为空，停止恢复" >&2; exit 1; }
    existing=$(psql -X -At -v ON_ERROR_STOP=1 -U postgres -d postgres -c "
        SELECT datname FROM pg_database
        WHERE datname NOT IN ('postgres', 'template0', 'template1')
        UNION ALL
        SELECT rolname FROM pg_roles
        WHERE rolname <> 'postgres' AND rolname !~ '^pg_'") || exit 1
    if [ -n "$existing" ]; then
        printf '目标集群不是空集群，停止恢复。已有：\n%s\n' "$existing" >&2
        exit 1
    fi
    gunzip -c -- "$SOURCE" \
        | LC_ALL=C sed '1,/^CREATE ROLE postgres;$/{/^CREATE ROLE postgres;$/d;}' \
        | psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -f -
)
```

---

## 验证备份

```bash
# 验证 tar 归档完整性
tar -tzf backup.tar.gz > /dev/null \
    && echo "[OK] 归档文件正常" \
    || echo "[FAIL] 归档文件损坏"

# 查看 SQL 备份内容（前几行）
zcat backup.sql.gz | head -10

# 列出所有备份并按大小排序
du -sh /backups/workspace_*.tar.gz | sort -h
```

---

## 自动化备份脚本

新归档通过校验并发布后，脚本只清理目标目录第一层中符合 `workspace_YYYYMMDD_HHMMSS.tar.gz` 格式且满足 `-mtime +14` 的普通文件。需要长期保留的归档请放到单独的子目录。

本任务生成可独立恢复的全量备份。若 `TAR_OPTIONS` 非空，脚本会在创建归档和清理旧备份前停止。请先核对其中的排除规则，将需要保留的规则写入下方命令，再仅为本任务清空该变量。

```bash
#!/bin/bash
set -euo pipefail

fail() {
    printf '[FAIL] %s\n' "$2" >&2
    exit "$1"
}
trap 'fail "$?" "备份在第 $LINENO 行失败"' ERR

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
    local day clock
    day='[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
    clock='[0-9][0-9][0-9][0-9][0-9][0-9]'
    LC_ALL=C find "$DEST" -maxdepth 1 -type f \
        -name "workspace_${day}_${clock}.tar.gz" \
        -mtime +"${KEEP_DAYS}" -delete \
        || fail "$?" "清理旧备份失败（$DEST）"
}

SOURCE="/path/to/project"
DEST="/backups/workspace"
KEEP_DAYS=14

PARENT=$(dirname -- "$SOURCE")
PROJECT=$(basename -- "$SOURCE")
if [[ ! -d "$PARENT/$PROJECT" || -L "$PARENT/$PROJECT" ]]; then
    fail 1 "请将 SOURCE 设为实际项目目录"
fi
mkdir -p "$DEST"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="${DEST}/workspace_${TIMESTAMP}.tar.gz"

# 检查目标空间
AVAIL_KB=$(df --output=avail "$DEST" | tail -1)
SOURCE_KB=$(du -sk "$SOURCE" | cut -f1)
if [ "$AVAIL_KB" -lt "$((SOURCE_KB * 2))" ]; then
    echo "[WARN] 目标空间可能不足：可用 $((AVAIL_KB/1024))MB，源数据 $((SOURCE_KB/1024))MB"
fi

umask 077
TMP_BACKUP=$(mktemp "${DEST}/.workspace_${TIMESTAMP}.XXXXXX")
trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

# 执行备份
tar -czf "$TMP_BACKUP" \
    --exclude='*/node_modules' \
    --exclude='*/__pycache__' \
    --exclude='*/*.log' \
    -C "$PARENT" -- "$PROJECT" \
    || fail "$?" "创建归档失败（$BACKUP_FILE）"

verify_archive "$TMP_BACKUP" \
    || fail "$?" "归档校验失败，已保留旧备份（$BACKUP_FILE）"

mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE"
TMP_BACKUP=""

rotate_backups
echo "[OK] 备份成功：$BACKUP_FILE ($(du -sh "$BACKUP_FILE" | cut -f1))"
echo "已清理 ${KEEP_DAYS} 天前的旧备份"
```

加入定时任务：

```bash
crontab -e
# 每天凌晨 2 点执行备份
0 2 * * * /path/to/workspace_backup.sh >> /var/log/workspace_backup.log 2>&1
```
