import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def main():
    parser = argparse.ArgumentParser(description="Build the Linux x86_64 Lambda package for the S3 cache publisher")
    parser.add_argument("output", type=Path, help="Destination ZIP file")
    output = parser.parse_args().output.absolute()
    scripts = Path(__file__).resolve().parent

    with TemporaryDirectory(dir=output.parent) as temporary:
        directory = Path(temporary)
        package = directory / "package"
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "--disable-pip-version-check", "--no-compile", "--only-binary=:all:",
                "--platform", "manylinux_2_28_x86_64", "--implementation", "cp", "--python-version", "3.14",
                "--target", str(package), "-r", str(scripts / "requirements-cache-inventory.txt"),
            ],
            check=True,
        )
        package_scripts = package / "scripts"
        package_scripts.mkdir()
        for name in ("s3_cache_inventory.py", "s3_cache_publisher.py"):
            shutil.copyfile(scripts / name, package_scripts / name)

        archive = directory / "publisher.zip"
        with ZipFile(archive, "w") as deployment:
            for path in sorted(package.rglob("*")):
                if path.is_file():
                    member = ZipInfo(path.relative_to(package).as_posix())
                    member.external_attr = 0o100644 << 16
                    deployment.writestr(member, path.read_bytes(), compress_type=ZIP_DEFLATED)
        archive.replace(output)


if __name__ == "__main__":
    main()
