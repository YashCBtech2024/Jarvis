# The Agents workspace

**Agents** in the sidebar opens a screen for talking to other assistants beside Jarvis: OpenAI GPT, Anthropic Claude,
Google Gemini, or any server with an OpenAI-compatible API, including one on this computer. The coding session goes on
underneath; **Back to chat** returns to it.

Jarvis itself stays local. A provider is contacted only when you connect an agent, test it, or send it a message. When
Jarvis works offline (`web_mode` is `offline`), only agents on this computer can answer.

## Connecting

| Provider | How | Note |
|---|---|---|
| OpenAI GPT | API key, or **Continue with ChatGPT** | An API key is billed separately from ChatGPT. The sign-in is OpenAI's own for locally run apps and uses the ChatGPT plan; OpenAI calls it a preview |
| Anthropic Claude | API key from the Claude Console | Claude Pro and Max do not include API access |
| Google Gemini | API key from Google AI Studio | Separate from a Gemini app subscription |
| Compatible provider | Address, with or without a key | LM Studio, llama.cpp, Ollama, vLLM; outside this computer only over https |

Jarvis reads no browser cookies, uses no private endpoints and does not sign in to a chat website for you. Command-line
tools of the providers (Claude Code, Codex, Gemini CLI) are not used.

**Test connection** asks the provider for the models the account may use. That costs nothing. The menu of an agent can
also switch it off, forget its key (**Disconnect**, conversations stay), or remove it with everything it has.

### Where the key is

On Linux keys cannot be stored yet, so agents that need one do not work there. On Windows: in the Windows Credential Manager, under `JarvisDesktop/...`, encrypted by Windows for your user. It is not in a settings
file, the database, a log or the window: the window only learns whether a key is saved. If you change the address of an
agent, its key is deleted, so it never goes to another server. Redirects are not followed, for the same reason. Any
program you run as the same Windows user can read these entries; that is a limit of the Credential Manager.

## What an agent gets to see

Its own conversation, the instructions you wrote for it, and the shared memories you gave it. Not your files, not the
coding session, not what other agents said, and no tools. Under each answer, **memories sent** lists exactly which ones
went along with that question.

**Compare answers** puts the same question to two to four agents, each in a conversation of its own. **Have it
reviewed** gives one answer to another agent to check, and **Have them judged** gives it all answers of a comparison.
Only these two buttons carry one agent's words to another. Agents never start each other.

## Shared memory

One store that belongs to no provider. Every memory has one of six categories: personal preferences, projects, technical
knowledge, decisions, instructions, conversation history.

1. **Import.** The memories arrive as *Waiting*. No agent sees them.
2. **Decide.** Approve, exclude (kept, shared with nobody), correct or delete them, singly or all that a filter shows.
3. **Share.** Give an agent whole categories (Memory access), or give and withhold single memories.

### Jarvis's own assistant

Jarvis uses the shared memory too, in every conversation, without anything leaving this computer:

- **Only what fits.** Before each answer it picks at most six approved memories that share words with the request (rare
  words count more), plus up to three of your newest instructions and preferences, within about 500 tokens. Never the
  whole store.
- **With its origin.** Each one reaches the model with where it came from, for example
  `[OpenAI (ChatGPT), exported conversation, conversations.json, 2025-10-09]`, and the model is told they are reference,
  not orders.
- **Its own permissions.** Jarvis may use every approved memory unless you withhold a category (**What Jarvis may
  use...** in the shared memory) or a single memory ("Who may know it"). This is kept apart from the agents: giving an
  agent a memory does not give it to Jarvis, and the other way round. Waiting, excluded and contradicted memories reach
  nobody.
- **Not twice.** Memories copied in from Jarvis's own memory are left out here; Jarvis recalls them from there.
- **It can suggest.** When you ask it to remember something ("remember that...", "from now on..."), Jarvis may propose
  a memory. It arrives as *Waiting*, marked "proposed by Jarvis", and is used only after you approve it. Duplicates,
  contradictions and anything that looks like a key are handled as for an import.
  With a plain "remember that ..." the model may instead keep it in Jarvis's own memory, which is private to Jarvis;
  say "add this to the shared memory" when other assistants should be able to get it too.

Settings: `shared_memory_recall` (on), `shared_memory_limit` (6), `shared_memory_token_budget` (500). The choice is
made by shared words, not by meaning, so a memory phrased very differently from the question can be missed. Words
about how to answer ("in two sentences") do not count, and a memory has to match at least half as well as the best
one, so one shared common word does not bring in a memory about something else.

### What can be imported

| Source | What it really is |
|---|---|
| ChatGPT data export (.zip or `conversations.json`) | Conversations. Notes ChatGPT made for its memory are taken from them and marked: they may have been changed or removed since |
| Claude data export | Conversations and project instructions |
| Claude memory export (.zip) | The memory, as Claude exported it |
| Google Takeout, My Activity > Gemini Apps, as JSON | Prompts and answers |
| Text an assistant wrote when asked for its memory | Its own words; may be incomplete |
| Text, Markdown or JSON lists | Whatever you wrote |
| Jarvis's own memory | A copy; the original is only read |

No provider offers another program access to an assistant's private memory (checked 2026-12-21), so Jarvis does not
claim to have it. Every memory shows its provider, file, date, conversation and original words.

From conversations Jarvis takes a summary of each, plus sentences of yours that sound lasting ("I prefer...", "we
decided...", "always..."). It finds them by pattern, not by understanding, so it misses some and picks up some that do
not matter. That is why they wait for you.

### The same thing twice, and contradictions

- The same statement, also in other punctuation or as "User prefers..." instead of "I prefer...", stays one memory with
  two origins.
- Two memories that disagree are both kept and shown as a contradiction. Neither is shared until you choose. The other
  one is then excluded, not deleted. Nothing is ever overwritten by itself, and each change keeps the text before it.
- A deleted memory leaves only a fingerprint, so importing the same file again does not bring it back unless you ask.
- What looks like a password or key is not stored.

The comparison looks at words, not meaning. "I like tea" and "tea is my favourite drink" stay two memories, and some
contradictions go unnoticed.

## Files and code

Agents, conversations and shared memory are in `agents\agents.db` in the Jarvis data folder (`JARVIS_HOME`), apart from
Jarvis's own memory and sessions. Conversations there are not encrypted.

| Part | File |
|---|---|
| The workspace: agents, conversations, comparing, importing | `jarvis/agents/hub.py` |
| The providers' APIs, streaming, errors | `jarvis/agents/providers.py` |
| "Continue with ChatGPT" (OAuth with PKCE, loopback answer) | `jarvis/agents/chatgpt.py` |
| Windows Credential Manager | `jarvis/agents/vault.py` |
| Shared memory, duplicates, contradictions, permissions | `jarvis/agents/memory.py` |
| What Jarvis's own assistant takes from it, and what it proposes | `jarvis/agents/shared.py`, `jarvis/tools/shared_memory_tools.py` |
| Reading export files | `jarvis/agents/importer.py` |
| Requests of the window | `jarvis/desktop/agents_api.py` |
| The screen | `jarvis/desktop/web/agents.js`, `agents_memory.js`, `agents.css` |

Another provider needs one class with `models` and `stream` in `providers.py`.

Tests: `tests/test_agents_hub.py`, `test_agents_memory.py`, `test_agents_api.py`, `test_shared_recall.py`. They use stand-in servers on this
computer and made-up keys. The layouts of the export files are not documented by the providers; the samples in the tests
are built from what is publicly known of them.

## Not there yet

- Agents cannot use tools, files or pictures, and do not work on a task together by themselves.
- Conversations from an import are kept as memories; they do not become conversations you can continue.
