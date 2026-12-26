# MSBuild console captures

[中文说明](README_zh.md)

These logs were recorded from .NET Framework MSBuild 4.8.9037.0 on Windows x64. A temporary C# project emits 22 obsolete-member warnings. The failure variant adds eight unresolved names. Each build ran with the normal console logger and with the minimal logger plus the summary switch. The captured exit codes and SHA-256 hashes are in [provenance.json](provenance.json).

The source paths for the temporary project and compiler are sanitized, and the UTF-8 files use LF for stable checkout hashes. The public BuildLog tests expand the stored goldens, verify zero Stash writes, and replay the same rows with CRLF and no recovery channel.

Run the capture script from the Tokenless directory on Windows with a .NET Framework MSBuild executable. Recaptured timestamps and elapsed times reflect the new run.

```powershell
python tests/capture_msbuild.py --msbuild "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\MSBuild.exe" --output .\msbuild-captures
```
