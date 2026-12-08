# Archived KomputerMechanic build-pack notes

> These instructions describe an older third-party prompt-pack workflow and are not the SOCOMEC installation guide. For the current application rebuild and startup steps, use [README.md](README.md).

This package has the prompts and guides to build NEXORA, a mission control dashboard for a fleet of Hermes agents. Here is what each file is and which ones you need.

## Pick your path

Use one pack from start to finish. Don't mix them: the prompts refer to each other by number, and the numbers are different in each pack.

**Starting with a fresh Hermes install?**
Part 1 raises a brand new crew: EXECUTOR as the orchestrator, plus three specialists (Research, Content Writer and Developer). Pick the prompt pack for the computer Hermes runs on:

- NEXORA-Prompts-Linux-KomputerMechanic.html (46 prompts, Linux server or VPS)
- NEXORA-Prompts-macOS-KomputerMechanic.html (46 prompts, Mac)
- NEXORA-Prompts-Windows-KomputerMechanic.html (46 prompts, Windows)
- NEXORA-Guide-Fresh-Hermes-KomputerMechanic.html (the build explained, same for all three)

**Already running a Hermes crew you want to keep?**
Use the Existing Crew files. Part 1 takes stock of the agents you already have instead of creating new ones, and nothing after that renames them, changes their models or rewrites their personalities (Part 1 only adds a short section about the team).

- NEXORA-Prompts-Existing-Crew-KomputerMechanic.html (43 prompts)
- NEXORA-Guide-Existing-Crew-KomputerMechanic.html

From Part 2 onward every pack builds the same dashboard.

## What each file is

| File | What it is |
|:--|:--|
| Dashboard template | Not in this package. Prompt 34 (Linux, macOS and Windows packs) or prompt 31 (Existing Crew) needs KomputerMechanic-NEXORA-Dashboard-Template.html, which comes with the full NEXORA package or a membership. |
| NEXORA-Prompts-...-KomputerMechanic.html | The build prompts. Open it in your browser. Every prompt has a Copy button, a short note on what it does, and what you should see afterwards. |
| NEXORA-Guide-...-KomputerMechanic.html | The same build explained in plain words: how it fits together, the terms it uses, and why each part is built the way it is. Read it once before you start, or whenever a step stops making sense. |

## Before you start

- Hermes Agent installed and answering in the terminal, on Linux, a Mac or Windows. Use the prompt pack for that system.
- Claude Code on the same machine. The first prompts go to your agent in the Hermes terminal chat, and the build itself runs in Claude Code. Each prompt says where it goes.
- Optional: a microphone for voice mode, and a webcam for Hand mode.

## Rather skip the build?

Members and Complete Kit buyers can run the auto-installer instead. It sets up the crew and the dashboard in one go and asks for your key. You'll find it on the tutorial page under Auto-Installer.

## Stuck?

Send a message through komputermechanic.com/contact with the prompt number and what you saw on screen.
