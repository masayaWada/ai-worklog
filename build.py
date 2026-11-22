#!/usr/bin/env python3
"""
PyInstaller で ai_worklog.py を単一の実行ファイル（onefile）にします。
GitHub Actions のリリースでも、手元でのビルドでも同じこのスクリプトを使います。

  python -m pip install "pyinstaller>=6,<7"
  python build.py                   # dist/ai-worklog.exe を作る（バージョンは git のタグから）
  python build.py --version 1.2.0   # バージョンを明示

出力
  dist/ai-worklog.exe          （Windows。他のOSでは拡張子なし）
  dist/ai-worklog.exe.sha256   チェックサム
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "ai-worklog"

VERSION_INFO = """VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('FileDescription', 'AI worklog - Claude Code / Codex activity calendar'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', '{name}'),
      StringStruct('OriginalFilename', '{name}.exe'),
      StringStruct('ProductName', '{name}'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def git_version():
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.strip()
        return out or "dev"
    except (OSError, subprocess.CalledProcessError):
        return "dev"


def main():
    ap = argparse.ArgumentParser(description="ai-worklog を onefile の実行ファイルにビルドします")
    ap.add_argument("--version", help="埋め込むバージョン（省略時は git describe）")
    args = ap.parse_args()
    version = (args.version or git_version()).lstrip("v")

    build = ROOT / "build"
    src_dir = build / "src"
    shutil.rmtree(build, ignore_errors=True)
    src_dir.mkdir(parents=True)

    # 追跡中のファイルは書き換えず、build/ にバージョン入りのコピーを作ってビルドする
    src = (ROOT / "ai_worklog.py").read_text(encoding="utf-8")
    src, n = re.subn(r'^__version__ = "dev"', f'__version__ = "{version}"', src, count=1, flags=re.M)
    if n != 1:
        sys.exit('ai_worklog.py に __version__ = "dev" の行が見つかりません')
    entry = src_dir / "ai_worklog.py"
    entry.write_text(src, encoding="utf-8")

    cmd = [sys.executable, "-m", "PyInstaller", "--onefile", "--console", "--clean", "--noconfirm",
           "--name", NAME, "--distpath", str(ROOT / "dist"), "--workpath", str(build / "work"),
           "--specpath", str(build)]
    if os.name == "nt":
        digits = [int(x) for x in re.findall(r"\d+", re.split(r"[-+]", version)[0])][:4]
        nums = tuple(digits + [0] * (4 - len(digits)))
        vfile = build / "version_info.txt"
        vfile.write_text(VERSION_INFO.format(nums=nums, version=version, name=NAME), encoding="utf-8")
        cmd += ["--version-file", str(vfile)]
    cmd.append(str(entry))

    print(f"ビルド: {NAME} {version}")
    subprocess.run(cmd, check=True)

    exe = ROOT / "dist" / (NAME + (".exe" if os.name == "nt" else ""))
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    sha = exe.with_name(exe.name + ".sha256")
    sha.write_text(f"{digest}  {exe.name}\n", encoding="utf-8")
    print(f"完成: {exe}（{exe.stat().st_size / 1e6:.1f} MB）")
    print(f"SHA256: {digest}")


if __name__ == "__main__":
    main()
