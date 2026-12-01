# Windows test VM

A clean Windows 11 Hyper-V VM on the maintainer desktop, reverted to a checkpoint before every
run. Both clean-machine checks run here as well as in the Debian harness:
[`fresh_debian_install.md`](fresh_debian_install.md) (install) and
[`first_ten_minutes.md`](first_ten_minutes.md) (install to first payoff).

Why a VM and not the desktop: the live Menhir already listens on 127.0.0.1:8100, and the compose
file `menhir up --compose-neo4j` writes hardcodes `container_name: menhir-neo4j` and port 7687
(`src/menhir/cli/setup.py`). A second install on the desktop collides with both and is not clean
(existing `~/.menhir`, pip cache, Python installs). Windows Sandbox and GitHub's Windows runners
cannot run Linux containers, so neither can test `--compose-neo4j`.

## One-time setup (the owner does this)

Each of these is a system change, a licence or a terms acceptance; an agent does not do them.

1. Enable Hyper-V (elevated PowerShell, then reboot):
   `Enable-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V-All`
2. Create a Generation 2 VM named `menhir-win` from a Windows 11 ISO: 4+ vCPUs, 8 GB **static**
   memory (nested virtualization does not support dynamic memory), 80 GB disk, Default Switch.
3. With the VM off, expose virtualization so Docker Desktop can run inside it:
   `Set-VMProcessor -VMName menhir-win -ExposeVirtualizationExtensions $true`
4. Inside the VM, install the **machine prep** (not measured, same as the Debian harness's prep):
   - Python 3.12 or 3.13 from python.org, "Add python.exe to PATH" ticked. Without it, `python`
     resolves to the Microsoft Store alias, which is a separate finding worth recording once.
   - Git for Windows (the README's shell snippets say to use Git Bash on Windows).
   - Docker Desktop with the WSL 2 backend, terms accepted, started once.
   - Nothing else: no Menhir, no clients, no `.menhir` directory.
5. Shut down and take the checkpoint: `Checkpoint-VM -Name menhir-win -SnapshotName clean`.

Record the Windows build, Python, Docker Desktop versions and the checkpoint date in the results
section of each workflow that uses the VM.

## Before each run

```powershell
# elevated, on the host
Restore-VMCheckpoint -VMName menhir-win -Name clean -Confirm:$false
Start-VM -Name menhir-win
vmconnect localhost menhir-win
```

Inside the VM, create the evidence folder `C:\menhir-runs\<run_id>` (run_id = UTC timestamp) and
keep a plain-text log there: each step, its start and end time, the command typed, and the last
lines of output on failure. Copy the folder to the host before reverting; the next revert erases it.

## Model credentials

Runs that need a model use the same gateway variables as the Debian harness (`LOCAL_LLM_*` or
`OPENAI_API_KEY`). The owner pastes them into the VM's `.env` when the step asks; they are never
written into this repo or the run log. Use `gpt-6-luna` with
`MENHIR_OPENAI_SERVICE_TIER=flex`; a full run costs a few cents, under the workspace's
pre-approved ceiling.

## After the run

Copy the evidence folder out, shut the VM down, and add a dated line to the results section of the
workflow you ran. File anything that failed as an issue after checking open issues first, with the
owner's yes.
