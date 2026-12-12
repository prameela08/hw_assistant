# Hardware Q&A Assistant

A command-line chatbot that answers questions about your computer's hardware in plain language, such as "How much RAM do I have?" or "Is my SSD NVMe?". The assistant reads real data from the machine through a fixed set of read-only tools instead of guessing.

Works on **Windows and Linux**.

## Example

```
you> Can I add more RAM, and how much?
bot> You have 16.0 GB installed in 1 of 2 slots. The board supports up to 64 GB.
     You could add a stick of up to 32.0 GB (1 free slot(s)). Note: estimate from
     firmware data; check your laptop model's spec sheet.
```

## Features

- Chat loop in the terminal, with follow-ups ("and what about the GPU?")
- LLM tool calling: the model chooses from 5 tools and answers only from their output
- Three backends: `offline` (no LLM), `ollama` (local model) and `anthropic` (Claude API)
- Output parsing into one structured format, identical on every OS
- RAM upgrade maths done in code, not by the LLM

## Setup

No installs are needed for offline mode.

```
python hw_assistant.py --backend offline
```

Other options:

```
# Local LLM, fully private (install Ollama first, then: ollama pull llama3.1)
python hw_assistant.py --backend ollama --model llama3.1

# Claude API (data is sent to the API)
pip install anthropic
set ANTHROPIC_API_KEY=your-key      # PowerShell: $env:ANTHROPIC_API_KEY="your-key"
python hw_assistant.py --backend anthropic

# Ask one question and exit
python hw_assistant.py --backend offline --ask "Is my SSD NVMe?"
```

## Tools

| Tool | Returns | Linux source | Windows source |
|---|---|---|---|
| `get_cpu_info` | model, cores, threads, clock | `lscpu` (falls back to `/proc/cpuinfo`) | `Win32_Processor` |
| `get_memory_info` | RAM, slots, max capacity, upgrade estimate | `free`, `dmidecode` (falls back to `/proc/meminfo`) | `Win32_OperatingSystem`, `Win32_PhysicalMemory` |
| `get_storage_info` | disks and type (NVMe SSD, SSD, HDD) | `lsblk` | `Get-PhysicalDisk` |
| `get_gpu_info` | graphics adapters | `lspci` | `Win32_VideoController` |
| `get_system_info` | vendor, model, BIOS, OS | `/sys/class/dmi/id`, `uname` | `Win32_ComputerSystem`, `Win32_BIOS` |

## Design decisions

**Safety**
- Every command is a hard-coded entry in an allow-list. The LLM only picks a tool name and never supplies a command or arguments.
- No shell is used, every command has a timeout, and all queries are read-only.
- An unknown tool name returns an error and runs nothing.

**Permissions**
- `dmidecode` needs root on Linux. The tool tries `sudo -n`, which never prompts for a password. If that fails, it returns `needs_root` and the assistant says the slot data is unavailable instead of guessing. On Windows the same data does not need admin rights.

**Accuracy**
- The system prompt requires answers to use tool output only, and to report errors, missing commands and unavailable data.
- RAM upgrade maths (free slots, largest stick) is computed in code, so the model never does arithmetic.

**Portability**
- OS-specific code lives in five small tool functions per OS. They return the same keys, so the chat loop and the LLM prompt do not change.
- Missing tools are reported clearly, and `lscpu` and `free` have `/proc` fallbacks.

**Privacy**
- `offline` and `ollama` keep everything on the machine. `anthropic` sends hardware info to the API, so it is opt-in.

## Limitations

- Offline mode uses keyword routing, so unusual phrasings may not match. The LLM backends handle these better.
- The maximum stick size is an estimate (board maximum divided by slot count). Firmware data can be wrong, and thin laptops often have soldered RAM.
- On Windows, GPU memory is not reported because `AdapterRAM` caps at 4 GB.
- Tested: Linux commands in a sandbox, Windows on a real laptop (offline backend). The LLM backends need an Ollama model or an API key to run.

## Ideas for next steps

- Unit tests with mocked command output
- More tools (battery, network, temperatures)
- macOS support via `system_profiler`
