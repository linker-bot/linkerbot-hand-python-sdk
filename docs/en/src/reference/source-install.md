# Installing from source

Use this guide to develop or debug the SDK from source. For normal use, follow [Quick Start](./quick-start.md).

The commands below use the public GitHub repositories. Python 3.10 or newer and Git are required. A30 protocol preview and RS485 support are available starting with version 1.0.1. A30 remains a protocol preview without hardware validation.

## 1. Create a virtual environment

Choose an empty working directory to hold the source and the environment. Run one of the following blocks from that directory.

Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
```

Windows PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

If activation is blocked, use `.\.venv\Scripts\python.exe` instead of `python` in the following commands.

## 2. Clone and install the Hand SDK

Run these commands in the same directory using Bash or PowerShell. The SDK pulls in a compatible Transport release from PyPI:

```bash
git clone https://github.com/linker-bot/linkerbot-hand-python-sdk.git
python -m pip install -e ./linkerbot-hand-python-sdk
python -m pip check
python -m pip show linkerbot-hand linkerbot-transport
```

If you also need to modify Transport, clone it in the same directory and install both packages in editable mode:

```bash
git clone https://github.com/linker-bot/linkerbot-transport.git
python -m pip install -e ./linkerbot-transport -e ./linkerbot-hand-python-sdk
python -m pip check
```

Install adapter drivers and the MiniCANFD vendor library separately.

New clones use the repositories' default branches. To reproduce a release or a test result, check out the matching tags or verified commits **before** running the installation command. Package version numbers alone may not distinguish an unreleased source checkout from PyPI; record the revisions with:

```bash
git -C linkerbot-hand-python-sdk rev-parse HEAD
git -C linkerbot-transport rev-parse HEAD  # Only if you cloned Transport
```

See [Interface preparation](./connection/prepare.md), [Manual connection](./connection/manual.md) and [RS485 connection](./connection/rs485.md) to configure your adapter. Continue with [Read the first angles](./quick-start.md#first-read).

## 3. Update an existing source installation

Activate the same environment and stop the programs using it. From the parent directory, update the current branch:

```bash
git -C linkerbot-hand-python-sdk pull --ff-only
python -m pip install -e ./linkerbot-hand-python-sdk
python -m pip check
```

If Transport is also installed in editable mode, update both repositories instead:

```bash
git -C linkerbot-transport pull --ff-only
git -C linkerbot-hand-python-sdk pull --ff-only
python -m pip install -e ./linkerbot-transport -e ./linkerbot-hand-python-sdk
python -m pip check
```

If Git reports local changes, a detached HEAD or diverging history, resolve the checkout state first. For tag-pinned installations, choose and check out the next matching release instead of pulling. Reinstall after dependency changes, then restart your programs.

For older clones, substitute your actual directory names; there is no need to rename them. If `origin` still uses an obsolete repository URL, correct it first:

```bash
git -C linkerbot-transport remote set-url origin https://github.com/linker-bot/linkerbot-transport.git
git -C linkerbot-hand-python-sdk remote set-url origin https://github.com/linker-bot/linkerbot-hand-python-sdk.git
```

## Return to PyPI packages

In the activated environment, reinstall the SDK and its dependencies from PyPI to replace editable packages, even if their version numbers match:

```bash
python -m pip install --upgrade --force-reinstall linkerbot-hand
python -m pip check
```

The published packages may not include the source features you were using. Check release notes before switching and restart your programs afterward. API migration notes remain in [Updating the SDK](./sdk-update.md).
