#!/usr/bin/env python3
"""
Hardware Q&A Assistant - Windows + Linux (CLI)

Design:
  1. TOOLS: a fixed allow-list of read-only inspectors. Each runs a hard-coded
     command (no shell, no user-controlled arguments) and returns the SAME
     structured dict on every OS, so the LLM / offline logic never changes.
        Linux   : lscpu, free, lsblk, lspci, dmidecode (root), /sys, /etc/os-release
        Windows : PowerShell Get-CimInstance / Get-PhysicalDisk (read-only queries)
  2. BRAIN: an LLM that chooses which tools to call and answers from tool results only.
        - anthropic : Claude API (needs ANTHROPIC_API_KEY)  -> data leaves machine
        - ollama    : local model, http://localhost:11434   -> fully private
        - offline   : keyword router + templates, no LLM    -> always works
  3. SAFETY: allow-list, timeouts, no shell, never prompts for passwords.

Run:
    python hw_assistant.py                       # auto-picks backend
    python hw_assistant.py --backend offline
    python hw_assistant.py --backend ollama --model llama3.1
    python hw_assistant.py --backend anthropic   # pip install anthropic
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import urllib.request

IS_WIN = platform.system() == "Windows"

# --------------------------------------------------------------------------
# 1. SAFE COMMAND RUNNERS  (the LLM can never supply a command)
# --------------------------------------------------------------------------
LINUX_ALLOWED = {
    "lscpu":         ["lscpu"],
    "free":          ["free", "-b"],
    "lsblk":         ["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,ROTA,TRAN,MODEL,MOUNTPOINT"],
    "lspci":         ["lspci"],
    "dmidecode_mem": ["dmidecode", "-t", "memory"],   # needs root
    "uname":         ["uname", "-srm"],
}
LINUX_NEEDS_ROOT = {"dmidecode_mem"}

# Fixed, read-only PowerShell queries. @(...) forces a JSON array even for 1 item.
_PS = "ConvertTo-Json -Compress -InputObject @({})"
WIN_ALLOWED = {
    "cpu":     _PS.format("Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,"
                          "NumberOfLogicalProcessors,MaxClockSpeed,L3CacheSize"),
    "os_mem":  _PS.format("Get-CimInstance Win32_OperatingSystem | Select-Object Caption,"
                          "TotalVisibleMemorySize,FreePhysicalMemory,Version"),
    "mem_arr": _PS.format("Get-CimInstance Win32_PhysicalMemoryArray | Select-Object MemoryDevices,"
                          "MaxCapacity,MaxCapacityEx"),
    "mem_dev": _PS.format("Get-CimInstance Win32_PhysicalMemory | Select-Object DeviceLocator,Capacity,"
                          "Speed,ConfiguredClockSpeed,SMBIOSMemoryType"),
    "disks":   _PS.format("Get-PhysicalDisk | Select-Object FriendlyName,MediaType,BusType,Size"),
    "gpu":     _PS.format("Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM,"
                          "DriverVersion"),
    "system":  _PS.format("Get-CimInstance Win32_ComputerSystem | Select-Object Manufacturer,Model"),
    "bios":    _PS.format("Get-CimInstance Win32_BIOS | Select-Object SMBIOSBIOSVersion"),
}


def _exec(argv, timeout=15):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "command timed out"}
    except OSError as e:
        return {"ok": False, "error": str(e)}
    if p.returncode != 0:
        return {"ok": False, "error": (p.stderr or "").strip() or f"exit code {p.returncode}"}
    return {"ok": True, "out": p.stdout}


def run(key: str) -> dict:
    """Linux: run an allow-listed command by key."""
    if key not in LINUX_ALLOWED:
        return {"ok": False, "error": f"command '{key}' is not allow-listed"}
    argv = list(LINUX_ALLOWED[key])
    if shutil.which(argv[0]) is None:
        return {"ok": False, "error": f"'{argv[0]}' is not installed on this system"}
    if key in LINUX_NEEDS_ROOT and os.geteuid() != 0:
        argv = ["sudo", "-n"] + argv          # -n: never prompt for a password
    r = _exec(argv, 8)
    if not r["ok"] and key in LINUX_NEEDS_ROOT:
        return {"ok": False, "needs_root": True,
                "error": "root permission required; run with sudo or allow this command "
                         "via passwordless sudo"}
    return r


def run_ps(key: str):
    """Windows: run an allow-listed PowerShell query by key; returns list of dicts."""
    if key not in WIN_ALLOWED:
        return {"ok": False, "error": f"query '{key}' is not allow-listed"}
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return {"ok": False, "error": "PowerShell is not available"}
    r = _exec([ps, "-NoProfile", "-NonInteractive", "-Command", WIN_ALLOWED[key]])
    if not r["ok"]:
        return r
    try:
        data = json.loads(r["out"]) if r["out"].strip() else []
    except json.JSONDecodeError:
        return {"ok": False, "error": "could not parse PowerShell output"}
    return {"ok": True, "rows": data if isinstance(data, list) else [data]}


def human(n) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def parse_size(text):
    """'16 GB' / '16384 MB' -> bytes (None if it can't be parsed)."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|B)\b", text or "", re.I)
    if not m:
        return None
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}[m.group(2).upper()]
    return int(float(m.group(1)) * mult)


def upgrade_estimate(total_slots, populated, installed, max_cap):
    """Deterministic RAM-upgrade maths (done in code, never left to the LLM)."""
    if not (total_slots and max_cap):
        return {"known": False, "reason": "slot count or maximum capacity not reported"}
    free = int(total_slots) - int(populated)
    remaining = int(max_cap) - int(installed)
    if free <= 0:
        return {"known": True, "free_slots": 0, "can_add": False,
                "reason": "all slots are in use; you would have to replace a module"}
    if remaining <= 0:
        return {"known": True, "free_slots": free, "can_add": False,
                "reason": "installed memory already equals the board maximum"}
    per_slot = int(max_cap) // int(total_slots)       # estimate: max capacity split evenly per slot
    return {"known": True, "free_slots": free, "can_add": True,
            "max_single_stick": human(min(per_slot, remaining)),
            "max_additional_total": human(remaining),
            "caveat": "estimate from firmware data; check your laptop model's spec sheet"}


def _proc_meminfo():
    """Fallback when `free` is missing: read /proc/meminfo."""
    try:
        kv = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                kv[k] = int(v.split()[0]) * 1024
        return {"total": human(kv["MemTotal"]), "used": human(kv["MemTotal"] - kv["MemAvailable"]),
                "available": human(kv["MemAvailable"])}
    except (OSError, KeyError, ValueError):
        return None


def _proc_cpuinfo():
    """Fallback when `lscpu` is missing: read /proc/cpuinfo."""
    try:
        with open("/proc/cpuinfo") as fh:
            text = fh.read()
    except OSError:
        return None
    m = re.search(r"model name\s*:\s*(.+)", text)
    return {"ok": True, "model": m.group(1).strip() if m else None, "architecture": platform.machine(),
            "physical_cores": None, "logical_cpus": len(re.findall(r"^processor\s*:", text, re.M)),
            "max_mhz": None, "l3_cache": None, "note": "read from /proc/cpuinfo (lscpu unavailable)"}


# --------------------------------------------------------------------------
# 2a. LINUX TOOLS
# --------------------------------------------------------------------------
def linux_cpu() -> dict:
    r = run("lscpu")
    if not r["ok"]:
        return _proc_cpuinfo() or r
    kv = {}
    for line in r["out"].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip()] = v.strip()
    try:
        cores = int(kv.get("Core(s) per socket", 0)) * int(kv.get("Socket(s)", 1))
    except ValueError:
        cores = None
    return {"ok": True, "model": kv.get("Model name"), "architecture": kv.get("Architecture"),
            "physical_cores": cores, "logical_cpus": kv.get("CPU(s)"),
            "max_mhz": kv.get("CPU max MHz"), "l3_cache": kv.get("L3 cache")}


def linux_memory() -> dict:
    result = {"ok": True}
    r = run("free")
    if r["ok"]:
        for line in r["out"].splitlines():
            if line.startswith("Mem:"):
                p = line.split()
                result.update(total=human(p[1]), used=human(p[2]),
                              available=human(p[6]) if len(p) > 6 else None)
    else:
        fb = _proc_meminfo()
        if not fb:
            return r
        result.update(fb)
        result["note"] = "read from /proc/meminfo (free unavailable)"
    d = run("dmidecode_mem")
    if not d["ok"]:
        result["slot_info"] = {"available": False, "reason": d["error"]}
        return result
    slots, max_cap, n_slots = [], None, None
    for block in d["out"].split("\n\n"):
        if "Physical Memory Array" in block:
            m = re.search(r"Maximum Capacity:\s*(.+)", block)
            n = re.search(r"Number Of Devices:\s*(\d+)", block)
            max_cap = m.group(1).strip() if m else None
            n_slots = int(n.group(1)) if n else None
        elif "Memory Device" in block and "Handle" in block:
            g = lambda rx: (re.search(rx, block).group(1).strip() if re.search(rx, block) else None)
            size = g(r"\n\s*Size:\s*(.+)") or "Unknown"
            slots.append({"slot": g(r"\n\s*Locator:\s*(.+)"), "size": size,
                          "type": g(r"\n\s*Type:\s*(.+)"), "speed": g(r"\n\s*Speed:\s*(.+)"),
                          "populated": not size.lower().startswith("no module")})
    total = n_slots or len(slots)
    populated = sum(x["populated"] for x in slots)
    installed = sum((parse_size(x["size"]) or 0) for x in slots if x["populated"])
    result["slot_info"] = {"available": True, "total_slots": total, "populated_slots": populated,
                           "installed_in_slots": human(installed),
                           "max_capacity_supported": max_cap, "slots": slots,
                           "upgrade": upgrade_estimate(total, populated, installed, parse_size(max_cap))}
    return result


def linux_storage() -> dict:
    r = run("lsblk")
    if not r["ok"]:
        return r
    try:
        data = json.loads(r["out"])
    except json.JSONDecodeError:
        return {"ok": False, "error": "could not parse lsblk output"}
    disks = []
    for d in data.get("blockdevices", []):
        name = d["name"]
        if d.get("type") != "disk" or name.startswith(("zram", "loop", "ram")) or int(d["size"]) == 0:
            continue
        if name.startswith("nvme") or d.get("tran") == "nvme":
            kind = "NVMe SSD"
        elif str(d.get("rota")) in ("0", "False", "false"):
            kind = "SSD (SATA/other)"
        else:
            kind = "HDD (rotational)"
        disks.append({"device": f"/dev/{name}", "size": human(d["size"]), "kind": kind,
                      "model": (d.get("model") or "").strip()})
    return {"ok": True, "disks": disks}


def linux_gpu() -> dict:
    r = run("lspci")
    if not r["ok"]:
        return r
    gpus = [re.sub(r"^\S+\s+", "", l) for l in r["out"].splitlines()
            if re.search(r"VGA compatible|3D controller|Display controller", l)]
    return {"ok": True, "gpus": gpus}


def linux_system() -> dict:
    out = {"ok": True}
    u = run("uname")
    if u["ok"]:
        out["kernel"] = u["out"].strip()
    for field, f in (("vendor", "sys_vendor"), ("product", "product_name"), ("bios_version", "bios_version")):
        try:
            with open(f"/sys/class/dmi/id/{f}") as fh:
                out[field] = fh.read().strip()
        except OSError:
            out[field] = None
    try:
        with open("/etc/os-release") as fh:
            m = re.search(r'PRETTY_NAME="?([^"\n]+)', fh.read())
            out["os"] = m.group(1) if m else None
    except OSError:
        out["os"] = None
    return out


# --------------------------------------------------------------------------
# 2b. WINDOWS TOOLS  (same output shape as the Linux ones)
# --------------------------------------------------------------------------
def win_cpu() -> dict:
    r = run_ps("cpu")
    if not r["ok"]:
        return r
    rows = r["rows"]
    if not rows:
        return {"ok": False, "error": "no CPU information returned"}
    return {"ok": True, "model": (rows[0].get("Name") or "").strip(),
            "architecture": platform.machine(),
            "physical_cores": sum(int(x.get("NumberOfCores") or 0) for x in rows),
            "logical_cpus": sum(int(x.get("NumberOfLogicalProcessors") or 0) for x in rows),
            "max_mhz": rows[0].get("MaxClockSpeed"),
            "l3_cache": f"{rows[0].get('L3CacheSize')} KB" if rows[0].get("L3CacheSize") else None}


# SMBIOS memory type codes -> names (common ones)
_MEMTYPE = {20: "DDR", 21: "DDR2", 24: "DDR3", 26: "DDR4", 34: "DDR5", 35: "LPDDR5"}


def win_memory() -> dict:
    os_ = run_ps("os_mem")
    if not os_["ok"]:
        return os_
    o = os_["rows"][0]
    total_kb, free_kb = int(o["TotalVisibleMemorySize"]), int(o["FreePhysicalMemory"])
    result = {"ok": True, "total": human(total_kb * 1024),
              "used": human((total_kb - free_kb) * 1024), "available": human(free_kb * 1024)}
    arr, dev = run_ps("mem_arr"), run_ps("mem_dev")
    if not (arr["ok"] and dev["ok"] and arr["rows"]):
        result["slot_info"] = {"available": False,
                               "reason": (arr if not arr["ok"] else dev).get("error", "no data")}
        return result
    a = arr["rows"][0]
    max_kb = a.get("MaxCapacityEx") or a.get("MaxCapacity") or 0
    slots = [{"slot": d.get("DeviceLocator"), "size": human(int(d.get("Capacity") or 0)),
              "type": _MEMTYPE.get(d.get("SMBIOSMemoryType"), f"code {d.get('SMBIOSMemoryType')}"),
              "speed": f"{d.get('ConfiguredClockSpeed') or d.get('Speed')} MT/s", "populated": True}
             for d in dev["rows"]]
    result["slot_info"] = {
        "available": True, "total_slots": a.get("MemoryDevices"),
        "populated_slots": len(slots),
        "max_capacity_supported": human(int(max_kb) * 1024) if max_kb else None,
        "installed_in_slots": human(sum(int(d.get("Capacity") or 0) for d in dev["rows"])),
        "slots": slots,
        "upgrade": upgrade_estimate(a.get("MemoryDevices"), len(slots),
                                    sum(int(d.get("Capacity") or 0) for d in dev["rows"]),
                                    int(max_kb) * 1024 if max_kb else None),
        "note": "Soldered (non-upgradable) RAM is common on thin laptops; slot count may still "
                "be reported by firmware. Check the laptop model's spec sheet before buying."}
    return result


def win_storage() -> dict:
    r = run_ps("disks")
    if not r["ok"]:
        return r
    disks = []
    for d in r["rows"]:
        bus, media = str(d.get("BusType") or ""), str(d.get("MediaType") or "")
        if bus.lower() == "nvme" or bus == "17":
            kind = "NVMe SSD"
        elif media.upper() == "SSD":
            kind = "SSD (SATA/other)"
        elif media.upper() == "HDD":
            kind = "HDD (rotational)"
        else:
            kind = f"unknown type (bus={bus or '?'}, media={media or '?'})"
        disks.append({"device": d.get("FriendlyName"), "size": human(d.get("Size") or 0),
                      "kind": kind, "model": d.get("FriendlyName") or ""})
    return {"ok": True, "disks": disks}


def win_gpu() -> dict:
    r = run_ps("gpu")
    if not r["ok"]:
        return r
    return {"ok": True, "gpus": [g.get("Name") for g in r["rows"] if g.get("Name")],
            "note": "Win32 AdapterRAM caps at 4 GB, so VRAM is not reported."}


def win_system() -> dict:
    out = {"ok": True, "kernel": None}
    s, b, o = run_ps("system"), run_ps("bios"), run_ps("os_mem")
    if s["ok"] and s["rows"]:
        out["vendor"], out["product"] = s["rows"][0].get("Manufacturer"), s["rows"][0].get("Model")
    if b["ok"] and b["rows"]:
        out["bios_version"] = b["rows"][0].get("SMBIOSBIOSVersion")
    if o["ok"] and o["rows"]:
        out["os"] = f"{o['rows'][0].get('Caption')} (build {o['rows'][0].get('Version')})"
    return out


# --------------------------------------------------------------------------
# 2c. TOOL REGISTRY (OS dispatch happens here, once)
# --------------------------------------------------------------------------
_impl = {
    "get_cpu_info":     (win_cpu if IS_WIN else linux_cpu),
    "get_memory_info":  (win_memory if IS_WIN else linux_memory),
    "get_storage_info": (win_storage if IS_WIN else linux_storage),
    "get_gpu_info":     (win_gpu if IS_WIN else linux_gpu),
    "get_system_info":  (win_system if IS_WIN else linux_system),
}
_desc = {
    "get_cpu_info": "CPU model, physical cores, logical CPUs, clock speed.",
    "get_memory_info": "RAM total/used/available, plus memory slots, populated slots and max "
                       "supported capacity when the OS lets us read them.",
    "get_storage_info": "Disks, sizes, and whether each is NVMe SSD, SATA SSD or HDD.",
    "get_gpu_info": "Graphics adapters.",
    "get_system_info": "Laptop vendor/model, BIOS, OS and kernel.",
}
TOOLS = {n: (_impl[n], _desc[n]) for n in _impl}

ANTHROPIC_TOOLS = [{"name": n, "description": d, "input_schema": {"type": "object", "properties": {}}}
                   for n, (_, d) in TOOLS.items()]
OLLAMA_TOOLS = [{"type": "function", "function": {"name": n, "description": d,
                 "parameters": {"type": "object", "properties": {}}}} for n, (_, d) in TOOLS.items()]

SYSTEM_PROMPT = (
    f"You answer questions about THIS computer's hardware (OS family: {platform.system()}). "
    "You must call the provided tools to get facts; never guess or use memory for specs. "
    "Use only values present in tool results. If a tool reports an error, a missing command, "
    "needs_root or slot_info.available=false, say exactly what is unavailable and why, and answer "
    "only the part you can support. Mention any 'note' field if it affects the answer. If the "
    "question is not about this machine's hardware, say so. Be concise and plain-language."
)


def call_tool(name: str) -> str:
    if name not in TOOLS:
        return json.dumps({"ok": False, "error": f"unknown tool {name}"})
    try:
        return json.dumps(TOOLS[name][0]())
    except Exception as e:  # a parser bug must never crash the chat
        return json.dumps({"ok": False, "error": f"tool failed: {e}"})


# --------------------------------------------------------------------------
# 3. BACKENDS
# --------------------------------------------------------------------------
class AnthropicBackend:
    def __init__(self, model):
        import anthropic  # pip install anthropic
        self.client = anthropic.Anthropic()
        self.model = model or "claude-sonnet-4-5"
        self.messages = []  # history -> follow-ups work

    def ask(self, text: str) -> str:
        self.messages.append({"role": "user", "content": text})
        for _ in range(6):  # bounded tool loop
            resp = self.client.messages.create(model=self.model, max_tokens=800, system=SYSTEM_PROMPT,
                                               tools=ANTHROPIC_TOOLS, messages=self.messages)
            self.messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason != "tool_use":
                return "".join(b.text for b in resp.content if b.type == "text")
            self.messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b.id, "content": call_tool(b.name)}
                for b in resp.content if b.type == "tool_use"]})
        return "Sorry, I couldn't complete that request."


class OllamaBackend:
    def __init__(self, model):
        self.model = model or "llama3.1"
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    def _post(self, payload):
        req = urllib.request.Request("http://localhost:11434/api/chat", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())

    def ask(self, text: str) -> str:
        self.messages.append({"role": "user", "content": text})
        for _ in range(6):
            msg = self._post({"model": self.model, "messages": self.messages,
                              "tools": OLLAMA_TOOLS, "stream": False})["message"]
            self.messages.append(msg)
            if not msg.get("tool_calls"):
                return msg.get("content", "")
            for c in msg["tool_calls"]:
                self.messages.append({"role": "tool", "content": call_tool(c["function"]["name"])})
        return "Sorry, I couldn't complete that request."


class OfflineBackend:
    """No LLM: keyword routing + templates. Follow-ups reuse the last topic."""
    ROUTES = [
        ("get_memory_info", r"\bram\b|memory|slot|upgrade"),
        ("get_storage_info", r"ssd|nvme|hdd|disk|storage|drive"),
        ("get_gpu_info", r"gpu|graphic|video card"),
        ("get_cpu_info", r"cpu|processor|core|thread"),
        ("get_system_info", r"model|vendor|bios|kernel|\bos\b|distro|windows|laptop"),
    ]

    def __init__(self, *_):
        self.last = None

    def ask(self, text: str) -> str:
        t = text.lower()
        tool = next((n for n, rx in self.ROUTES if re.search(rx, t)), None)
        if tool is None and self.last and re.search(r"\band\b|what about|how about", t):
            tool = self.last
        if tool is None:
            return ("I can answer questions about RAM, storage, CPU, GPU and the system model. "
                    "I don't know how to answer that one.")
        self.last = tool
        d = json.loads(call_tool(tool))
        if not d.get("ok"):
            return f"I couldn't read that: {d.get('error')}"
        return getattr(self, "fmt_" + tool)(d, t)

    def fmt_get_memory_info(self, d, t):
        si = d.get("slot_info", {})
        asks_upgrade = re.search(r"upgrade|add|more|slot|max", t)
        if si.get("available") and asks_upgrade:
            up = si.get("upgrade", {})
            s = (f"You have {si.get('installed_in_slots')} installed in {si['populated_slots']} of "
                 f"{si['total_slots']} slots. The board supports up to "
                 f"{si['max_capacity_supported'] or 'an unknown capacity'}.")
            if up.get("known") and up.get("can_add"):
                s += (f" You could add a stick of up to {up['max_single_stick']} "
                      f"({up['free_slots']} free slot(s)). Note: {up['caveat']}.")
            elif up.get("known"):
                s += f" You can't simply add RAM: {up['reason']}."
            if si.get("note"):
                s += " Note: " + si["note"]
            return s
        s = f"You have {d['total']} RAM ({d['used']} used, {d['available']} available)."
        if not si.get("available") and asks_upgrade:
            s += f" I can't tell about free slots or max capacity: {si.get('reason')}."
        return s

    def fmt_get_storage_info(self, d, t):
        if not d["disks"]:
            return "I couldn't find any physical disks."
        return "\n".join(f"{x['device']}: {x['size']} - {x['kind']}" for x in d["disks"])

    def fmt_get_gpu_info(self, d, t):
        return ("GPU(s): " + "; ".join(d["gpus"])) if d["gpus"] else "I couldn't detect a GPU."

    def fmt_get_cpu_info(self, d, t):
        cores = f"{d['physical_cores']} cores / " if d.get("physical_cores") else ""
        mhz = f"max {d['max_mhz']} MHz" if d.get("max_mhz") else "max clock unknown"
        return f"{d['model']} - {cores}{d['logical_cpus']} logical CPUs, {mhz}."

    def fmt_get_system_info(self, d, t):
        s = f"{d.get('vendor') or 'Unknown vendor'} {d.get('product') or ''}, {d.get('os') or 'unknown OS'}"
        return s + (f", kernel {d['kernel']}." if d.get("kernel") else ".")


# --------------------------------------------------------------------------
def pick_backend(name, model):
    if name == "anthropic" or (name == "auto" and os.environ.get("ANTHROPIC_API_KEY")):
        return AnthropicBackend(model), "anthropic (data is sent to the API)"
    if name == "ollama":
        return OllamaBackend(model), "ollama (local, private)"
    return OfflineBackend(), "offline (no LLM, fully private)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="auto", choices=["auto", "anthropic", "ollama", "offline"])
    ap.add_argument("--model", default=None)
    ap.add_argument("--ask", help="ask one question and exit")
    a = ap.parse_args()
    brain, label = pick_backend(a.backend, a.model)
    if a.ask:
        print(brain.ask(a.ask))
        return
    print(f"Hardware assistant ({platform.system()}) - backend: {label}\nType a question, or 'quit'.")
    while True:
        try:
            q = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if q.lower() in {"quit", "exit"}:
            break
        if q:
            try:
                print("bot>", brain.ask(q))
            except Exception as e:
                print("bot> error:", e)


if __name__ == "__main__":
    main()
