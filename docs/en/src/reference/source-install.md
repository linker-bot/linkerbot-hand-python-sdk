# Installing from source

Use this guide to develop or debug the SDK from source. For normal use, follow [Quick Start](./quick-start.md).

You need Python 3.10 or newer, Git and access to the matching development sources.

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

## 2. Install Hand for development

For Python-only changes, use the 2.1.1 sources of `linkerbot-hand-python-sdk` and place the full `linkerbot-transport` wheel for your Python version, operating system and CPU architecture in `./wheels`. A Transport installation older than 2.1.1 cannot be reused. From the parent directory in Bash or PowerShell:

```bash
python -m pip install --find-links ./wheels --only-binary=linkerbot-transport "linkerbot-transport==2.1.1" -e ./linkerbot-hand-python-sdk
python -m pip check
python -m pip show linkerbot-hand linkerbot-transport
```

**Only if you are changing native code:** follow the source build instructions in the matching Transport checkout. Use a verified set of compatible revisions for the Python and C++ repositories. You need a C++17 compiler, Python development headers, Eigen3 and the matching Transport, Hand and Arm C++ sources. Once the build prerequisites are ready, use these commands **instead of** the wheel install above:

```bash
python -m pip install -e "./linkerbot-transport[all]" -e ./linkerbot-hand-python-sdk
python -m pip check
```

Use a single matched build for local candidate wheels. Even identical version
strings can refer to different native interfaces. If `open()` reports an
incompatible Transport wheel, use a fresh environment with the matching pair.
The built-in runtime checks this before acquiring a channel.

Test the Python imports and native Hand bindings without connecting hardware:

```bash
python -c "from linkerbot_hand import HandDevice, discover_hands; from linkerbot_transport._native import HandRuntime, hand_can_generation, hand_classic, hand_fd, hand_modbus, hand_schedule; assert hand_can_generation and callable(HandRuntime.close_until)"
```

Install adapter drivers and the MiniCANFD vendor library separately. See [Interface preparation](./connection/prepare.md), [Manual connection](./connection/manual.md) and [RS485 connection](./connection/rs485.md), then [Read the first angles](./quick-start.md#first-read).

## 3. Update an existing source installation

Stop programs using the environment and activate it. From the parent directory:

```bash
git -C linkerbot-hand-python-sdk pull --ff-only
```

For a pinned checkout, select the matching revision instead. Resolve any local changes or diverging history before updating. Rerun the installation commands from step 2 if dependencies changed. When updating native sources, update the matching repositories together and rebuild the Transport extension: editable installs do not recompile C++ on import. Restart your programs.

## Return to PyPI packages

Use a fresh virtual environment and follow [Quick Start](./quick-start.md). This avoids mixing an unreleased Transport with released SDKs in the same environment. See [Updating the SDK](./sdk-update.md) for API migration notes.
