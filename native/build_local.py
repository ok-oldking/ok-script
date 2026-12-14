"""Build the current interpreter's Windows extension for projects linked to ok/."""
import argparse
import filecmp
from pathlib import Path
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-build-isolation", action="store_true",
                        help="Use the current environment's setuptools and pybind11")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.implementation.name != "cpython":
        parser.error("Use the Windows CPython interpreter that will run ok-script")

    source = Path(__file__).resolve().parent
    target = source.parent / "ok" / "_bin" / ("ok_script_native" + sysconfig.get_config_var("EXT_SUFFIX"))
    work = source / "build"
    work.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=work) as tmp:
        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", tmp]
        if args.no_build_isolation:
            cmd.append("--no-build-isolation")
        subprocess.run([*cmd, str(source)], check=True)
        wheel, = Path(tmp).glob("ok_script_native-*.whl")
        with ZipFile(wheel) as archive:
            candidate = Path(archive.extract(target.name, tmp))

        # Import in a child so the loader releases its Windows file lock before
        # replacement. Verify the staged file even if a wheel is installed.
        subprocess.run([sys.executable, "-I", "-c", (
            "import pathlib, sys; sys.path.insert(0, sys.argv[1]); "
            "import ok_script_native as m; "
            "assert pathlib.Path(m.__file__).samefile(sys.argv[2]); "
            "from ok_script_native import WGCSession, BitBltSession, DesktopDuplication, count_color, filter_matches"
        ), tmp, str(candidate)], check=True)
        target.parent.mkdir(exist_ok=True)
        if target.exists() and filecmp.cmp(candidate, target, shallow=False):
            print(f"Already up to date: {target}")
            return
        try:
            candidate.replace(target)
        except PermissionError as exc:
            raise SystemExit(f"Cannot replace {target}. Close apps using it and retry. {exc}") from exc
        print(f"Ready for linked projects: {target}")


if __name__ == "__main__":
    main()
