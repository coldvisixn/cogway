# Cogway — quick start

Codex, Claude Code and OpenCode, running on your Notion AI account.
Four steps, about five minutes.

🇷🇺 [Русская версия](QUICKSTART.ru.md) · 📖 [Full documentation](README.md) · 💬 [Telegram: @oxyarmor](https://t.me/oxyarmor)

> **Would rather not do it by hand?** Install [OpenCode](https://opencode.ai) —
> it installs independently of Cogway and runs on free models. Open this folder
> in it, pick a free model (**DeepSeek V4 Flash**, for example) and say:
> *"install this project following the instructions in AGENTS.md"*. The agent
> does everything below.
>
> <sub>This step needs plain `opencode`, not `cogway opencode`: the second one
> already goes through the bridge, which does not exist yet. Claude Code and
> Codex cannot do the install for the same reason — they have no provider until
> it is finished.</sub>

---

## Step 1. Install two tools

| | Where from | Watch out for |
|---|---|---|
| **Node.js 18+** | [nodejs.org](https://nodejs.org/) | take the LTS version |
| **Python 3.10+** | [python.org](https://www.python.org/downloads/) | on Windows, tick **Add python.exe to PATH** |

Then **close the terminal and open it again** — otherwise it will not see the
new commands.

## Step 2. Install Cogway

If you do not have the project folder yet:

```
git clone https://github.com/coldvisixn/cogway.git
cd cogway
```

<sub>Without Git: on the [project page](https://github.com/coldvisixn/cogway)
press **Code → Download ZIP** and unpack it.</sub>

Then, inside the folder:

```
cogway setup
```

<sub>Linux/macOS: `./cogway setup`. If the wrapper does not run at all,
`node cli/index.mjs setup` does exactly the same thing.</sub>

This installs the dependencies, writes a `.env`, registers your
Codex / Claude Code / OpenCode, and starts the bridge. Your existing editor
settings are not erased — the needed keys are merged in, and a backup is taken
before anything is written.

## Step 3. Your Notion token

1. Open [notion.so](https://www.notion.so) and sign in
2. Press **F12**
3. **Application** (**Storage** in Firefox) → **Cookies** → `https://www.notion.so`
4. Find the row **`token_v2`** and copy its **Value**

Then:

```
cogway login
```

Paste the value → **Enter** → **Ctrl+Z** and **Enter** on Windows, or
**Ctrl+D** on Linux/macOS.

The token is read straight from standard input, so it never reaches your shell
history or the process list. It stays on your disk.

## Step 4. Check it

```
cogway doctor --live
```

`--live` sends one short request per model and shows **which of them your
Notion plan can actually reach**. All green — you are done.

Restart your editor and pick a Notion model from its model list.

---

## FAQ

**Which models will I see?**
Whatever your Notion plan gives you. `cogway doctor --live` prints the exact
list and says plainly if one is unavailable. Selecting an unavailable model in
your editor is pointless — no answer will come back.

**Is a free Notion account enough?**
Yes, but not for long. All three models answer on a clean free account,
including Opus 5 — verified. But the free Notion AI allowance is a **one-time
trial**: it is granted once and does not come back. When it runs out Notion
offers a paid plan, and until you take one the models stop answering.

Check your own account with `cogway doctor --live`.

**How many requests do I get?**
As many as your Notion plan allows. Cogway adds nothing and bypasses nothing.
One account handles **one request at a time**. On the free plan that budget is
a one-time trial, not a monthly quota.

**An account died. How do I put in a new token?**
The same command as the first time — it replaces the session in place:

```
cogway login
cogway restart
```

For a named account, say which one: `cogway login --account account-02`.
Before asking for the token the command says which file it is replacing, and
the new token is verified against Notion first — paste a bad one and the
working session stays.

`--account auto` is **not** for replacing: it takes the next free slot and
leaves the dead account occupying its own, and there are only ten slots.

**All my accounts died. How do I start from scratch?**
Free the slots and register new sessions:

```
cogway logout --all
cogway login
cogway login --account auto
cogway restart
```

`cogway logout` with no options deletes nothing — it only lists what is stored.
To drop a single account: `cogway logout --account account-02`.

Whether to register fresh Notion accounts is your decision and your risk:
accounts created back to back from one machine look linked to Notion and tend
to be actioned as a batch. Details in `docs/scaling.md`.

**Can I connect several accounts?**
Yes, up to 10:

```
cogway login --account auto
cogway restart
```

Several accounts buy you **parallel sessions**, not a faster single task: one
conversation always runs through one account.

**How long do accounts created back to back survive?**
Probably not long. Accounts registered from the same browser, machine and IP
look linked to Notion, and enforcement usually lands on all of them at once
rather than one by one. Treat such a pool as a temporary resource, not as
infrastructure, and keep nothing important in those workspaces.

**What does running out of Notion AI allowance look like?**
The model stops answering and `cogway doctor --live` reports `empty_text`.
Notion does not signal this through the API — the human-readable notice ("you
have used up your Notion credit") is visible only on notion.so. Open the site
to confirm. A paid plan's allowance resets on its own schedule; the free one is
granted **once and does not renew**. Cogway cannot change that and does not
try — the account simply leaves the rotation with an escalating pause instead
of hammering Notion for nothing.

**Nothing works, what now?**
Start with `cogway doctor --live` — it names the exact cause and the command
that fixes it. The full error catalogue is in [README.md](README.md) →
Troubleshooting.

**My antivirus or SmartScreen complains**
The bridge starts as a background process through PowerShell, which Windows
SmartScreen and some antivirus products treat as suspicious. Allow it, or add
the project folder to the exclusions.

**Does my code go to Notion?**
What goes to Notion is whatever your editor puts in the request — the same code
and files it would send to any other provider. Those become real conversations
in your Notion workspace. Cogway itself stores no conversation content.

**How do I update?**

```
cogway update
```

**How do I remove it?**

```
cogway stop
cogway uninstall
```

Your editor settings return to how they were. After that just delete the
folder.

---

## Author

Cogway is made by **[@oxyarmor](https://t.me/oxyarmor)** — the developer's
Telegram channel. Stuck on the install, got an idea, found a bug? Write there.
New versions and Notion-side breakage are announced there first. If it saved
you an afternoon, a thank you reaches the channel too.

👉 **<https://t.me/oxyarmor>**

---

⚠️ This is an unofficial integration with Notion's private API, not affiliated
with Notion and not endorsed by it. It uses the `token_v2` browser cookie —
treat that value like a password. Notion can change its API at any time.
