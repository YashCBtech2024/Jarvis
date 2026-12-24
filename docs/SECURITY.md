# Security and privacy

## What leaves the computer

Nothing, unless you ask for it:

- **Setup** downloads the parts you approve from GitHub, Hugging Face and Microsoft.
- **Web requests** ("search the internet for …", "open https://…") go to the sites and free search sources named in the [web guide](guides/WEB.md). "Work offline" turns them off.
- **The Agents screen** can talk to hosted assistants if you connect one with your own key. Until then it does nothing. What an agent gets to see is in its [guide](guides/AGENT_WORKSPACE.md).
- MCP servers you configure yourself do what they do.

There is no telemetry and no update check.

## What is stored

Conversations, memory, settings and logs are in `data\` inside the Jarvis folder, unencrypted, readable by whoever can read your files. Jarvis also records its tool calls and their outcomes there
(`/dataset` shows, deletes or turns this off); that record never leaves the folder. Text that looks like a key or password is removed before it is written, which cannot catch everything.

## What Jarvis may do

- Writing files, deleting and running commands ask for your approval in the default mode. The mode `yolo` does not ask: use it only in a folder you could lose.
- Files outside the project need approval in every mode, and system and credential folders are refused.
- A program that Jarvis runs has **your** rights. Approval is the protection, not a sandbox. Read a command before you allow it.
- Text in files and web pages can try to give a language model instructions. Jarvis treats it as content, but a small model can be misled. Be careful with projects you do not trust.

The model server and the desktop backend listen on `127.0.0.1` only, and the desktop needs a token made anew at each start.
On Linux other users can see the command lines of programs, so the window gets a code instead that works once and for two minutes, and exchanges it for the token.

## Downloads

Setup uses `https` only and compares every file with a SHA-256 written into the program, except Microsoft's Visual C++ installer, whose content changes: there it demands a valid Microsoft signature.
A file that does not match is deleted, never used. Files are taken out of archives by name, without their folders, so an archive cannot write elsewhere.

The released programs are not code-signed. Compare their checksums with the release page.

## Reporting a problem

Please use **Security > Report a vulnerability** on the GitHub page of this project rather than a public issue. There is no guaranteed response time: this is one person's project.
