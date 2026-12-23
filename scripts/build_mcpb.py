"""Build the Claude Desktop extension (.mcpb) of this server from the repository.

Usage: .venv\\Scripts\\python.exe scripts\\build_mcpb.py [--out dist] [--print-manifest]

The bundle is the `uv` server type of manifest 0.4. Claude Desktop downloads uv itself at
install and runs `uv sync` in the extension's folder: uv installs a Python and the
dependencies from the bundle's pyproject.toml and uv.lock, so the person's computer needs no
Python. The bundle holds five files:

- manifest.json - built here (_MANIFEST). The install form's address and PAT fields take
  their title and description from connector/mcpb-user-config.json, which
  scripts/gen_pat_article.py writes from the PAT article snapshot; the folder for files is
  written here (_FILES_FOLDER). The tool list is read from server.py.
- server.py - as it is.
- pyproject.toml - the project's name, version and dependencies, from the repository's
  pyproject.toml, and the Python versions CI tests (_PYTHON_BELOW): uv would otherwise pick
  a newer Python than any test ran on.
- uv.lock - written by `uv lock` at build time, so every install gets the versions this
  build resolved. Needs uv on PATH.
- icon.png - connector/icon.png as it is: the extension's icon, a 512 x 512 PNG, the size
  Claude Desktop recommends. The manifest's `icon` names it.

Two addresses are settings, not literals of this repository: YB_MCPB_PRIVACY_POLICY_URL,
the privacy policy, and YB_MCPB_KB_URL, the knowledge base with no path - each the
environment variable, or the same line in the git-ignored .env. The extension links to the
PAT article twice: the long description ends with a link in words of its own (_KB_LINK),
and documentation, a link Claude Desktop labels itself, points there too. The article's
path comes from connector/mcpb-user-config.json.

The zip's entries carry a fixed date, so the same files make the same bundle. The file's name
holds no version: a link to the latest release's file needs the same name in every release.
"""
import argparse
import asyncio
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

PRIVACY_SETTING = "YB_MCPB_PRIVACY_POLICY_URL"
KB_SETTING = "YB_MCPB_KB_URL"

# The newest Python CI tests is 3.13 (.github/workflows/ci.yml); the bundle stays below the
# next one. tests/test_mcpb_manifest.py keeps the two in step.
_PYTHON_BELOW = "3.14"

# Install-form field -> the environment variable it feeds. Its title and description come
# from connector/mcpb-user-config.json for the two that are there.
_FIELDS = {
    "cloud_address": "YB_CLOUD_BASE_URL",
    "personal_access_token": "YB_CLOUD_PAT_TOKEN",
    "files_folder": "YB_CLOUD_FILES_DIR",
    "read_only": "YB_CLOUD_READ_ONLY",
}

# Variables filled from Claude Desktop's own folders, not from the form. The form stores
# the folder's default "${DOWNLOADS}" as typed, unexpanded; here Desktop expands it, and the
# server falls back to it when the form's value is not an absolute path.
_DESKTOP_ENV = {"YB_CLOUD_FILES_DIR_DEFAULT": "${DOWNLOADS}"}

_FILES_FOLDER = {
    "type": "directory",
    "title": "Folder for files",
    "description": ("Where the connector saves the Excel files you export and reads the files "
                    "you ask it to import. It works only with files in this folder and its "
                    "subfolders: a path elsewhere is refused."),
    "required": False,
    "default": "${DOWNLOADS}",
}

# Desktop passes a boolean field to the server as the text "true" or "false".
_READ_ONLY_FIELD = {
    "type": "boolean",
    "title": "Read-only mode",
    "description": ("Offer Claude only the tools that read: nothing in your Cloud can be changed "
                    "through the connector. Turn it on when you only look at reports and "
                    "settings."),
    "required": False,
    "default": False,
}

# Customer-facing: no stand, id, ticket or gap number, no name of a document of this
# repository (tests/test_mcpb_manifest.py checks it).
_MANIFEST = {
    "manifest_version": "0.4",
    "name": "your-bourse-cloud",
    "display_name": "Your Bourse Cloud",
    "description": ("Configure and monitor your Your Bourse Cloud: MT4 bridges and MT5 "
                    "gateways, liquidity providers and pools, FIX sessions, symbols, floating "
                    "leverage, and the trade and FIX reports."),
    "long_description": (
        "Lets Claude read and change the configuration of your Your Bourse Cloud through its "
        "API, with your personal access token (PAT) and its roles: what the token may not do, "
        "the connector cannot do either.\n\n"
        "At install it asks for the address of your Cloud and a PAT. Claude Desktop stores the "
        "PAT encrypted for your user account and hands it only to this connector.\n\n"
        "Excel exports land in the folder for files (Downloads unless you choose another), "
        "and an import with a bare file name is read from there."),
    "author": {"name": "Your Bourse"},
    "keywords": ["your bourse", "cloud", "mt4", "mt5", "bridge", "liquidity", "fix"],
    "icon": "icon.png",
}

# The long description's last paragraph, which Claude Desktop shows as Markdown: a link to
# the PAT article in words of our own. {url} is the article's address.
_KB_LINK = "Need help issuing a PAT? [More details in the knowledge base]({url})"


def _repo_pyproject(root: pathlib.Path) -> dict:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def requires_python(root: pathlib.Path) -> str:
    """The repository's lower bound, capped below the first Python CI does not test."""
    return f"{_repo_pyproject(root)['requires-python']},<{_PYTHON_BELOW}"


def tool_names(root: pathlib.Path) -> list[str]:
    """The tools server.py registers, in its order. Every tool: the manifest lists what a
    client can be offered, so read-only mode on the build machine must not shrink it."""
    os.environ.pop("YB_CLOUD_READ_ONLY", None)
    sys.path.insert(0, str(root))
    try:
        import server
        return [tool.name for tool in asyncio.run(server.mcp.list_tools())]
    finally:
        sys.path.remove(str(root))


def manifest(root: pathlib.Path, privacy_policy_url: str, kb_url: str) -> dict:
    """The bundle's manifest.json. Raises ValueError without an https privacy policy URL or
    knowledge base address."""
    if not privacy_policy_url.startswith("https://"):
        raise ValueError(f"No privacy policy URL: set {PRIVACY_SETTING} (in the environment or "
                         "the git-ignored .env) to the https address of the privacy policy.")
    if not kb_url.startswith("https://"):
        raise ValueError(f"No knowledge base address: set {KB_SETTING} (in the environment or "
                         "the git-ignored .env) to the https address of the knowledge base, "
                         "with no path.")
    config = json.loads((root / "connector" / "mcpb-user-config.json").read_text(
        encoding="utf-8"))
    texts = config["userConfig"]
    article = kb_url.rstrip("/") + config["source"]["path"]
    user_config = {
        "cloud_address": {"type": "string", **texts["YB_CLOUD_BASE_URL"], "required": True},
        "personal_access_token": {"type": "string", **texts["YB_CLOUD_PAT_TOKEN"],
                                  "sensitive": True, "required": True},
        "files_folder": dict(_FILES_FOLDER),
        "read_only": dict(_READ_ONLY_FIELD),
    }
    python = requires_python(root)
    return {
        **_MANIFEST,
        "long_description": (f"{_MANIFEST['long_description']}\n\n"
                             f"{_KB_LINK.format(url=article)}"),
        "documentation": article,
        "version": _repo_pyproject(root)["version"],
        "server": {
            "type": "uv",
            "entry_point": "server.py",
            "mcp_config": {
                # Claude Desktop runs its own uv in place of "uv", in the extension's folder.
                # --frozen: a start uses the lock as it is and never resolves again.
                "command": "uv",
                "args": ["run", "--frozen", "--directory", "${__dirname}", "server.py"],
                "env": {**{var: f"${{user_config.{key}}}" for key, var in _FIELDS.items()},
                        **_DESKTOP_ENV},
            },
        },
        "tools": [{"name": name} for name in tool_names(root)],
        "tools_generated": False,
        "privacy_policies": [privacy_policy_url],
        "compatibility": {"platforms": ["win32", "darwin"], "runtimes": {"python": python}},
        "user_config": user_config,
    }


def bundle_pyproject(root: pathlib.Path) -> str:
    """The bundle's pyproject.toml: what uv needs to install the dependencies, no more."""
    project = _repo_pyproject(root)
    dependencies = "".join(f"    {json.dumps(d)},\n" for d in project["dependencies"])
    return ("# Written by scripts/build_mcpb.py from the repository's pyproject.toml.\n"
            "[project]\n"
            f"name = {json.dumps(project['name'])}\n"
            f"version = {json.dumps(project['version'])}\n"
            f"description = {json.dumps(project['description'])}\n"
            f"requires-python = {json.dumps(requires_python(root))}\n"
            f"dependencies = [\n{dependencies}]\n")


def stage(root: pathlib.Path, folder: pathlib.Path, privacy_policy_url: str,
          kb_url: str) -> None:
    """Write every file of the bundle but uv.lock into folder."""
    data = manifest(root, privacy_policy_url, kb_url)
    (folder / "manifest.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (folder / "pyproject.toml").write_text(bundle_pyproject(root), encoding="utf-8")
    shutil.copyfile(root / "server.py", folder / "server.py")
    shutil.copyfile(root / "connector" / "icon.png", folder / "icon.png")


def lock(folder: pathlib.Path) -> None:
    """uv.lock for the staged pyproject.toml, resolved for every platform."""
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is not on PATH - it writes the bundle's uv.lock. "
                           "Install it: https://docs.astral.sh/uv/getting-started/installation/")
    subprocess.run([uv, "lock", "--quiet"], cwd=folder, check=True)


BUNDLE_FILES = ("manifest.json", "pyproject.toml", "server.py", "uv.lock", "icon.png")


def pack(folder: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    """Zip the bundle's files, with a fixed date, into target."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in BUNDLE_FILES:
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, (folder / name).read_bytes())
    return target


def file_name(data: dict) -> str:
    """The .mcpb's name for a manifest."""
    return f"{data['name']}.mcpb"


def setting(root: pathlib.Path, name: str) -> str:
    """A build setting from the environment, else from the git-ignored .env."""
    value = os.environ.get(name, "")
    env_file = root / ".env"
    if not value and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition("=")
            if key.strip() == name:
                value = rest.strip().strip('"').strip("'")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(ROOT / "dist"), help="folder for the .mcpb")
    parser.add_argument("--print-manifest", action="store_true",
                        help="print manifest.json and build nothing")
    args = parser.parse_args()
    privacy, kb = setting(ROOT, PRIVACY_SETTING), setting(ROOT, KB_SETTING)
    try:
        if args.print_manifest:
            print(json.dumps(manifest(ROOT, privacy, kb), indent=2))
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            stage(ROOT, folder, privacy, kb)
            lock(folder)
            data = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            target = pack(folder, pathlib.Path(args.out) / file_name(data))
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"build_mcpb: {exc}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    print(f"{target} | version {data['version']} | {target.stat().st_size} bytes | "
          f"{len(data['tools'])} tools | sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
