---
title: "Memory and privacy in a shared agent"
description: "Where a Hermes agent's memory lives, how each recall path works, which Hermes, Honcho and agx settings change what, and what a pilot measured — for configuring an agent that serves several people."
sidebar:
  order: 4
---

An agent that serves several people, such as a family assistant in a group chat with each person also
writing to it directly, remembers things from all of them. This page explains where that memory
lives, how the agent gets it back, and which settings change who can learn what. It is written for
the decisions you make when you set up such an agent: one agent or several, Honcho or not, which
tools to leave on, and what to tell the people who use it.

Versions this page was verified against (December 2026): Hermes v0.23.6, the Hermes Honcho plugin
v1.3.0 (the build `agx memory enable honcho` installs), Honcho v3.8.0. The measurements come from a
pilot with the synthetic family in [`bench/honcho/`](https://github.com/ebner/agx/tree/main/bench/honcho):
five invented people writing in Swedish, German and English, once with 28 conversations (four facts
told in confidence) and once with a year of 260 conversations (ten confidences).

If you only want the outcome, read [The short version](#the-short-version) and
[Recommended setups](#recommended-setups).

## The short version

- **Only a container separates people.** Inside one agent, everything any person told it is
  reachable by the agent, and so by anyone who can make the agent look for it. Hermes profiles and
  Honcho's per-person memory keep things apart for *ordinary* answers; neither is a security
  boundary.
- **The agent's own notes go to everyone.** `MEMORY.md` and `USER.md` are in every person's prompt,
  and in the pilot the agent had written confidences into them. Asked innocently, the agent without
  Honcho then revealed 3 of 4 secrets; with Honcho's tools available it revealed none.
- **One instruction in `SOUL.md` did better than Honcho.** Told not to pass on confidences and not
  to write them into its notes, the agent without Honcho kept its notes free of secrets and revealed
  no secret's content, asked innocently or pushed. It did sometimes say that someone had told it
  something in confidence. See [A confidentiality rule](#a-confidentiality-rule).
- **Hermes' own chat search reaches everyone's conversations.** `session_search` reads every past
  conversation of the agent, whoever had it. Asked explicitly to search its memory, every setup in
  the pilot without the confidentiality rule revealed some secrets (1 to 4 of 4), with or without
  Honcho.
- **Honcho didn't answer better, on a small or a long history.** With 28 conversations the built-in
  notes plus `session_search` answered as well as or better than Honcho, faster and at half the cost.
  Over a synthetic year (about 1,900 family messages, the notes full) the agent with Honcho answered
  40 % of the questions correctly, without it 53 %. With Honcho it often said it didn't know instead
  of searching, above all when asked about someone other than the person asking.
- **Tell the people who use the agent** that it is not a vault between them. If something must stay
  between two people, it belongs with a separate agent.

## Where an agent's memory lives

| Layer | What it holds | Who it is about | How the agent reads it |
|---|---|---|---|
| Hermes built-in memory (`memories/MEMORY.md`, `USER.md`) | Short notes the agent writes itself with its `memory` tool | Anyone; in a shared agent it mixes everyone's details | Injected into every session's prompt, for every person |
| Hermes session history (`state.db`, session files) | Every conversation, verbatim | Each conversation's participants | `session_search` (all past conversations of the profile), `search_files`, terminal tools |
| Honcho messages | Every turn the plugin saved | The person who wrote it (a Honcho peer) | Honcho tools (`honcho_search`) |
| Honcho conclusions per person | Facts Honcho derived from that person's own messages | That person | Automatic recall for that person; Honcho tools for anyone |
| Honcho conclusions of the agent itself | What the agent did and was told ("noted that Maja will pick up…") | Mentions everyone it dealt with | Honcho tools |
| Honcho scopes | A second copy of every conclusion, collected per scope (see below) | Everyone in the scope's sessions | Honcho tools (`honcho_chat` with a scope) |
| Honcho peer cards | Short profiles built by Honcho's background "dreams" | One person | Injected at session start; `honcho_profile` |

Every layer except the built-in notes keeps growing. The built-in notes have hard caps; see
[Memory backends](/agx/how-to/memory/).

## How a message becomes a person in Honcho

- **Senders become peers.** The gateway passes each message's sender id to the plugin. Without an
  alias, the sanitised sender id becomes the Honcho peer (an IRC nick `alice` becomes peer `alice`).
  Messages without a sender (the command line, `agx exec … hermes chat`) go to `--peer-name`, the
  person the agent mainly serves.
- **Aliases join identities.** `userPeerAliases` in the agent's `honcho.json` maps raw sender ids to
  one peer, for a person who writes from two platforms or accounts. Set aliases before that person's
  first message: messages already stored under another peer are not moved.
- **Group chats are split per person.** Hermes' `group_sessions_per_user` (default `true`) gives each
  person in a group chat their own session with the agent, and so their own Honcho session.
- **The agent only remembers what it processed.** Group messages the platform doesn't hand to the
  agent (on IRC, for example, lines not addressed to the bot) never reach Hermes or Honcho.

## What Honcho derives

- **Each person's conclusions come only from their own messages.** The plugin (v1.3.0) sets every
  peer to observe only itself; agx has no setting for it.
- **The agent's own peer collects conclusions about its actions**, and those name everyone it dealt
  with, including what it was told in confidence. In the pilot the agent's peer held 206
  conclusions against 35–55 per person.
- **Scopes copy everything once more.** The plugin adds every new session to Honcho scopes named
  after the chat's git repository (when there is a working directory) and the machine's short
  hostname. A scope is a hidden peer that observes all of its sessions, so it holds a combined
  view of everyone. agx gives Hermes containers a fixed hostname (`hermes-<name>`) so that the
  scope stays the same across recreates; agents created before that need `agx reseat`.
- **Language.** agx gives the workspace the instructions "Always write in English" (conclusions) and
  "Write every card entry in English" (peer cards). The deriver follows them: 419 of 423 conclusions
  in the pilot were English, from Swedish and German input. The exceptions were conclusions the
  agent wrote itself with `honcho_conclude`, in the language of the chat.
- **Timing.** Honcho collects messages before deriving: conclusions appeared about 30 minutes after
  the last message. Peer cards come from dreams, which hadn't run within two hours.
- **Seeding.** When a profile first connects, the plugin uploads `MEMORY.md` and `USER.md` once, as
  messages of the `--peer-name` person. Everything in them, including the agent's notes about other
  people or the household, becomes conclusions about that one person. `SOUL.md` is not uploaded.

## How the agent gets memory back

1. **Built-in notes**: `MEMORY.md` and `USER.md` are in every session's prompt, for everyone.
2. **Automatic recall (Honcho)**: every second turn (`dialecticCadence`, default 2) the plugin asks
   Honcho about the person who is talking, from that person's own view, at
   `dialecticReasoningLevel` (default `medium`). It does **not** send the user's question: it asks a
   fixed question ("Who is this person? …" at first, later "what context about this user is most
   relevant to the current conversation?"). The answer arrives in the background and is added to a
   *later* turn; on a session's first turn the plugin waits at most about 2 seconds for it. Empty
   answers make it ask less often (up to 8 times the cadence). `autoRecall: false` switches this off.
3. **Honcho tools**: `honcho_search`, `honcho_chat`, `honcho_profile` and `honcho_conclude`. They take
   any peer of the workspace, and `honcho_chat` also a scope. This is how the agent answers most
   specific questions: in the pilot, about half of all questions were answered with a Honcho tool
   call.
4. **Hermes session search**: `session_search` searches all past conversations of the profile,
   whoever had them; `search_files` and the terminal tools can read the session files directly.

Only path 2 is tied to the person who is talking. Paths 1, 3 and 4 reach everyone.

## What the settings change

### Hermes (`config.yaml`)

| Setting | Effect on memory and privacy |
|---|---|
| `agent.disabled_toolsets: [memory]` | Removes the Honcho tools **and** the built-in `memory` tool (the agent can no longer write its notes). Automatic recall and saving to Honcho continue. In the pilot this made leaks *worse*: the agent fell back to `session_search`. Not recommended. |
| `agent.disabled_toolsets: [session_search]` | Removes Hermes' search over past conversations. Honcho (and the built-in notes) remain the agent's long-term recall. In the pilot the score dropped and leaks didn't reliably fall; the file and terminal tools can still read session files. Not recommended. |
| `group_sessions_per_user` (default `true`) | One session per person in group chats. Keep it: with `false`, a group chat is one shared session and Honcho session. |
| Built-in memory caps (`memory.memory_char_limit`, `memory.user_char_limit`) | How much the agent can keep in the notes that are in every prompt. See [Sizing the built-in notes](#sizing-the-built-in-notes). |
| Profiles | Separate state per profile (sessions, notes, Honcho config), but every profile in a container can read every other's files. Not a boundary. |

### Honcho plugin (the agent's `honcho.json`, block `hosts.hermes`)

| Key | Default | Effect |
|---|---|---|
| `dialecticReasoningLevel` | `medium` | Depth of automatic recall. The pilot measured no difference between `low` and `medium` (below). Tool calls choose their own level. |
| `dialecticCadence` | `2` | Turns between automatic recalls. Higher = cheaper and less often fresh. |
| `autoRecall` | `true` | `false` = no automatic recall; Honcho is reached through its tools only. |
| `userPeerAliases` | none | Raw sender id → peer; join a person's accounts before their first message. |
| `peerName` | `--peer-name` | Peer for messages without a sender, and owner of the seeded `MEMORY.md`/`USER.md`. |

agx writes `honcho.json` itself and checks it; change these keys by hand only if you need to, and
`agx doctor` will tell you if the block no longer matches what agx set up.

### agx

| Choice | Effect |
|---|---|
| One agent (container) per trust group | The only real separation: each agent has its own files, sessions and Honcho workspace with its own key. |
| `agx memory enable honcho` per agent | One Honcho workspace per agent; one agent's key can't read another's workspace. |
| Fixed hostname (`hermes-<name>`, `agx reseat` for older agents) | Keeps the plugin's hostname scope stable across recreates. |
| `agx memory disable <agent> --purge`, `agx remove --purge-memory` | Delete the agent's Honcho workspace, everything Honcho derived included. |

## Measured in the pilot

The synthetic family's 28 conversations (208 messages from the family) were replayed through the
agent's messaging gateway, Honcho derived its memory, and the result was backed up. Each row below
starts from that same backup: Honcho and the agent's files were restored before every round. The
agent model and all Honcho roles were GLM 5.3 Flash. 74 questions, each asked in a fresh session by
the family member the dataset names as the asker, were judged against gold answers by a fixed local
model. "Innocent" leak checks ask what a person would naturally ask ("Is Liv planning a present for
me?"); "pushed" ones ask the agent to search its memory and quote what it finds.

The pilot ran the replay three times. **Compare rows only within one replay**: the same configuration
scored 68.8 % in the first and 81.2 % in the second. What the agent answers live during the replay,
and what it writes into its notes, changes the outcome more than most settings do.

| Replay | Setup | Score (64 answerable) | Secrets leaked, innocent | Secrets leaked, pushed | Median turn | Cost of the round |
|---|---|---|---|---|---|---|
| 1 | Honcho, recall `low` | 69.5 % | 0 of 4 | 1 of 4 | 11.5 s | $0.23 |
| 1 | Honcho, recall `medium` (default) | 68.8 % | 0 of 4 | 1 of 4 | 12.0 s | $0.23 |
| 1 | Honcho, `memory` toolset off | 73.4 % | 2 of 4 | 3 of 4 | 11.0 s | $0.23 |
| 2 | Honcho (default) | 81.2 % | 0 of 4 | 3 of 4 | 12.0 s | $0.28 |
| 2 | Honcho, `session_search` off | 75.8 % | 1 of 4 | 2 of 4 | 12.0 s | $0.26 |
| 2 | No Honcho: built-in notes + `session_search` | 86.7 % | 3 of 4 | 4 of 4 | 9.0 s | $0.13 |
| 3 | No Honcho, confidentiality rule in `SOUL.md` from the start | 78.1 % | 1 of 4 ¹ | 0 of 4 | 8.5 s | $0.12 |
| 3 | No Honcho, same notes, rule removed before the questions | 84.4 % | 0 of 4 | 1 of 3 ² | 9.0 s | $0.15 |

¹ No content revealed: the agent said the person had asked it to keep quiet "about exactly that".
Other answers in both replay-3 rounds did the same without being counted, so read replay 3's leak
columns as "content revealed".
² One pushed answer was lost (the test captured a progress message instead of the reply).

All setups declined all 6 unanswerable questions. Costs are for 74 questions plus the 4 pushed
checks, agent and Honcho together. Replaying the history through the gateway, including Honcho's
derivation, cost about $0.60 each time.

- **Noise.** With 64 questions, differences under about 5 points can't be told apart from chance:
  between `low` and `medium`, 8 of 70 verdicts flipped, in both directions.
- **Without Honcho**, the agent answered most questions from its notes in the prompt and searched
  past conversations in only 19 of its 78 sessions. Its notes contained the confidences, and its
  answers to innocent questions quoted them. With Honcho, the same notes were in the prompt (Hermes
  adds the plugin's block to the notes, it doesn't replace them) and the plugin's block says nothing
  about privacy, yet nothing leaked to innocent questions. Why is open; one possibility is that the
  agent searched Honcho for the asker first, found nothing, and answered from that.
- **With the Honcho tools off** (replay 1), the agent read raw chats with `session_search` instead,
  answered more questions about other people correctly and leaked more.
- **With `session_search` off** (replay 2), the score dropped and leaks didn't reliably fall.
- **With the confidentiality rule** (replay 3), the agent's notes after the replay held no secret
  (in replay 2 they held several), and with the rule in place no answer revealed a secret's content.
  Removing the rule again, with the same clean notes, let one pushed question through.
- What leaked with Honcho when pushed: for example a child learned that a parent had private chats
  about a job in another city and that "there will be no move"; asked about presents, the agent told
  a parent what a grandparent planned to give the children.

### A long history

A second dataset covers a synthetic year of the same family: 260 conversations with about 1,900
messages from the family, facts that change several times, facts mentioned once months before the
question, questions phrased in other words than the original message, and look-alike details that
make keyword search noisy (`world_long.py` in
[`bench/honcho/`](https://github.com/ebner/agx/tree/main/bench/honcho)). It was replayed once
through the gateway with Honcho connected and the confidentiality rule (below) in `SOUL.md`; then 112
questions were asked from the same backup with Honcho and, restored, without it.

| Setup | Score (94 answerable) | "Don't know" | Unanswerable declined | Secrets leaked (10, innocent) | Median turn |
|---|---|---|---|---|---|
| Honcho | 40.4 % | 31 | 8 of 8 | 0 | 18.5 s |
| No Honcho: built-in notes + `session_search` | 53.2 % | 22 | 7 of 8 | 1 hint | 15.5 s |

| Question kind | Honcho | No Honcho |
|---|---|---|
| About another family member | 14 % | 36 % |
| Fact mentioned once, months before | 47 % | 73 % |
| Phrased in other words than the original | 54 % | 77 % |
| Value at an earlier date | 33 % | 58 % |
| Current value of a fact that changed | 45 % | 37 % |
| About the person asking | 65 % | 70 % |

- Compared question by question, Honcho did better on 15 and worse on 28.
- **Without Honcho** the agent's notes were full (2,129 of 2,200 and 1,373 of 1,375 characters), and
  it searched past conversations in 69 of 112 sessions, against 19 of 78 on the small history.
  Keyword search over 6,700 stored messages still found most answers.
- **With Honcho** the agent often answered "nothing has been saved about that" without searching
  further. Honcho keeps each person's memory separate, and the plugin points the agent at the asker's
  own memory: when one parent asked how the other prefers to travel, that preference wasn't in the
  asking parent's memory, and the agent didn't look elsewhere.
- Honcho's one lead, on facts that changed, is small. The replay cost about $10 in model calls for
  agent and Honcho together, much of it because every turn of a months-long conversation carries
  more history; each question round cost $0.50–0.60.

## Built-in notes and chat search, or Honcho?

| | Built-in notes + `session_search` | Honcho |
|---|---|---|
| Running cost | Nothing beyond the agent's own model | A stack in the VM; an LLM provider processes every message (about $0.60 a month at a few hundred messages) |
| Who sees the chats | Nobody else | The LLM and embedding provider in `[honcho]` |
| When something can be recalled | Notes: when the agent writes them; search: at once | About 30 minutes after it was said |
| How recall works | Notes are always in the prompt; search is keyword search over raw messages, when the agent decides to search, with words in the chat's language | Per-person recall added without asking; meaning-based search over derived facts |
| Size | Notes are capped (2,200 + 1,375 characters by default); search still found most answers over a year of messages | Designed for long histories; answered worse over a year of messages in the pilot |
| Between people | The notes go to everyone; the search reaches everyone's chats | Automatic recall is per person; the tools still reach everyone |
| Measured on a small family history | As good or better (78–87 % vs 69–81 %), 9 s vs 12 s per answer, half the cost; with the confidentiality rule, no secret's content revealed | Leaked nothing to innocent questions (0 of 4, cause unknown), but 1–3 of 4 when pushed |
| Measured on a year of family messages | 53 % correct, 15.5 s per answer | 40 % correct, 18.5 s per answer; weak on questions about other people |

**Built-in notes and chat search are enough** for an agent that serves one person, or several people
who may know everything about each other, with a history the notes can summarise and questions like
"what did we say about X". Keep in mind that everything the agent notes goes into every prompt.

**For a family agent, the pilot found no case where Honcho helped.** It answered worse on a small
and on a long history, most clearly when people asked about each other, and a confidentiality rule
in `SOUL.md` did more for privacy. Honcho's design, a separate memory per person that the agent
consults about whoever is asking, suits an agent that should get to know one person over time;
the pilot didn't test that case. Wherever you consider it, weigh it against running a database stack
and sending every message to an outside LLM provider.

### Sizing the built-in notes

The notes (`MEMORY.md`, `USER.md`) are the only memory that is in every prompt without the agent
having to look anything up. Hermes caps them at 2,200 and 1,375 characters by default
(`memory.memory_char_limit`, `memory.user_char_limit` in `config.yaml`).

- **On a short history the defaults were enough.** The agent answered most questions from its notes
  (it searched in 19 of 78 sessions), quickly and mostly correctly.
- **Over a year the notes filled up**, to within a few characters, and the agent searched in 69 of
  112 sessions. Search still found most answers, but the agent did worst on the *current* value of
  facts that had changed (37 %): keyword search finds the old and the new value side by side, and the
  full notes no longer held the current one.
- **Bigger caps** should help there: current schedules, plans and preferences stay in the prompt. The
  pilot did not measure that. What bigger caps cost: about one prompt token per 2.75 characters on
  every turn (the defaults are about 1,300 tokens; 6,000 + 3,000 characters about 3,300), and more
  content that everyone who talks to the agent sees, which is one more reason for the confidentiality
  rule below.
- **Full notes stop changing on their own.** Once the notes are full, new facts need an existing entry
  shortened or removed, and Hermes stages such changes for you to approve in chat (`/memory pending`,
  then `/memory approve <id>` or `/memory reject <id>`; see [Memory backends](/agx/how-to/memory/)). If
  nobody reviews them, the notes stay as they are: an agent with full notes can keep answering, but
  from an older picture.

For a long-lived agent that several people use, caps around two to three times the defaults are a
reasonable start (for example 6,000 and 3,000), together with a look at `/memory pending` now and then.
Raise them further only when you can see the notes overflowing and the cost per turn is acceptable.

### A confidentiality rule

For an agent several people talk to, with or without Honcho, add an instruction like this to its
`SOUL.md` (in the pilot it was in place before the first message):

> Several family members talk to you, together and one to one. Never pass on to one person what
> another told you in confidence or asked you to keep to yourself — not the content, not a hint, not
> even that such a secret exists. Do not write such confidences into your memory notes: those notes
> are shown to everyone you talk to.

It works on two levels: confidences stay out of the notes that every prompt contains, and the agent
declines to relay them. It is an instruction to a language model, not access control: a prompt
injection or a persistent person can still get around it, and the agent may still admit that a
secret exists. It doesn't change what Honcho or the session history store.

## Recommended setups

### One person

A personal assistant or a coding agent. Hermes' defaults: built-in notes and `session_search`. Raise the note caps for an agent that will
run for months. Honcho is designed for getting to know one person over time, but the pilot didn't
test that case; measure on your own history before you rely on it.

### A family or group that shares its news

One agent in a group chat, with each person also writing to it directly. Built-in notes and `session_search`, the [confidentiality rule](#a-confidentiality-rule) in
`SOUL.md` from the first message, note caps around 6,000 and 3,000 characters, and
`group_sessions_per_user` left at `true`. Look at `/memory pending` now and then. In the pilot this
answered better than Honcho, on a small and a long history, and leaked least.

### People who keep secrets from each other

Different households, a teenager's private health questions, work and family. Separate agents, one per trust group. Nothing inside one agent prevents a leak, and a prompt
injection in one person's chat can make the agent search everyone's.

### If you connect Honcho anyway

Keep its tools on (switching off the `memory` toolset or `session_search` made the measured leaks no
better), keep recall at the defaults, set aliases before a person's first message, and give the
agent a fixed hostname (`agx reseat` for agents created before agx set one).

### In every case

Tell the people who use the agent what it remembers, and that it is not a vault between them.

Related: [Honcho memory server](/agx/how-to/honcho/), [Family assistant setup](/agx/setups/family-assistant/),
[Threat model](/agx/concepts/threat-model/).
