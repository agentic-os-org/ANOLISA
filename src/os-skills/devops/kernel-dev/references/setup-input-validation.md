# setup.sh 构建目录路径校验与排查

`scripts/setup.sh` 在第 5 步验证内核构建目录。此时第 4 步的软件包安装已经完成，
路径错误会使脚本以状态 1 退出，已安装的软件包会保留。

## 确认脚本检查的路径

1. 非空的 `KERNEL_BUILD_DIR` 指定构建目录。相对路径以启动脚本时的工作目录为准。
   变量未设置或为空时，脚本使用 `/lib/modules/<运行中的内核版本>/build`。
2. 脚本先校验输入路径，再检查目录是否可读、可进入，以及 `Makefile` 是否为可读的普通文件。
   链接断开、目录缺失或 `Makefile` 不可用时，按对应的错误提示处理。
3. 在输出 `Kernel build directory` 之前，脚本解析符号链接并校验完整的物理路径。
   父目录和当前工作目录的名称也可能出现在物理路径中。

两次校验都遵循[构建目录字符规则](verify-env-control.md)。
换行、回车、制表符、其他 C0 控制字符、DEL、C1 控制字符和非法 UTF-8 都会导致失败。
空格、中文和字面上的反斜杠可以保留。例如，目录名中的两个字符 `\n` 与实际换行符不同。

## 查看隐藏字符

在启动脚本的工作目录中，使用与脚本相同的 `KERNEL_BUILD_DIR` 值运行以下 Bash 命令。
只需有权进入该目录。子 shell 退出后，当前工作目录保持不变。

```bash
(
    LC_ALL=C
    dir=${KERNEL_BUILD_DIR:-/lib/modules/$(uname -r)/build}
    printf 'Input   %q\n' "$dir"
    case "$dir" in
        /*) ;;
        *) dir="./$dir" ;;
    esac
    CDPATH= cd -P -- "$dir" 2>/dev/null || exit 1
    printf 'Target  %q\n' "$PWD"
)
```

`%q` 用 Bash 转义形式显示路径。若 `Input` 为 `build`，而 `Target` 以 `headers\n'` 结尾，
则换行符属于实际目录名。即使旁边有一个名为 `headers` 的目录，两者也不能互换。
在 C 语言环境下，合法的多字节字符也会显示为转义字节。

## 根据错误恢复

- `Kernel build directory path must not contain newlines or control characters` 表示某次路径校验失败。
  检查输入值和链接目标，选择名称有效、与运行内核匹配的构建树。仅更改链接名无法修复目标目录名。
- `Cannot resolve kernel build directory` 表示脚本无法取得物理路径。
  如果上面的命令只显示 `Input`，请检查目录是否被移动、链接是否失效以及各级目录的访问权限。

修正路径后重新运行 `scripts/setup.sh`。确认第 5 步输出预期的实际目录，
并等待编译器、Make 和 kmod 校验完成后再使用开发环境。
