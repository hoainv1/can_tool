# Programming sequences (JSON)

The Software Download page runs a *sequence*: an ordered list of **stages** (the boxes of the flow
diagram), each made of **steps** (the UDS actions behind the box).

| Button | What it does |
|--------|--------------|
| **Import Sequence...** | Asks for a JSON file and replaces the flow with it. The `options` stored in the file (fingerprint, checkboxes, timing) are applied to the page. A file with mistakes is refused and every problem is listed. |
| **Save Current Sequence...** | Writes the flow shown on the page, plus the current options and timing, as JSON. Edit it and import it again. |
| **Default** | Goes back to the built-in H-OTA flow (CS-11825 Figures 3 + 4, as in [`H-OTA_Programming_Flow.md`](../sw_download_doc/H-OTA_Programming_Flow.md)). |

**Importing only reads the file.** Nothing about it is stored: no copy, no remembered path or folder, and the
options it contains are not saved as your page settings. The next time the tool starts it shows the built-in flow
and your own settings again. Only **Save Current Sequence...** writes a file.

Start from [`default_hota.json`](default_hota.json) (the built-in flow) or
[`example_negative_tests.json`](example_negative_tests.json) (a small test with expected negative
responses). HEX files are **not** stored in a sequence: choose them on the page as usual.

## Editing the steps on the page

Double-click a box of the flow (or right-click it and choose **Edit [X]...**) to edit that stage. Nothing is applied before **OK**,
and the same checks as for *Import Sequence* run while you type.

| Control | What it does |
|---------|--------------|
| fields of a step | change the request bytes, the expected response, the security level, the address / size override ... |
| **+ Add after** (per step) | inserts a new step right after this one - pick the type: *Delay*, *Request*, *Global message*, *Security access*, *Request download*, *Transfer data*, *Tester present* |
| **+ Add step** (bottom) | appends a step at the end of the stage; also the way to fill a stage that has no steps |
| **Duplicate** | inserts a copy of the step (with the values typed so far) right after it |
| **Remove** | deletes the step; a stage may end up with no steps |
| **▲ / ▼** | moves the step up / down |
| **Restore original** | puts the stage's original steps back |

**A delay between two steps** is a *Delay* step: use **+ Add after** on the first of the two steps and choose
*Delay*, then enter the wait in milliseconds (0 - 600000, a new one starts at 100 ms). The engine waits that long
before it sends the next step; the Tester Present keeps running during the wait.

A new step starts with harmless values (a request is *3E 00* with the answer *7E 00*) that you then change.
The edited stage is marked on the flow, shows up in the log (`step 2 added: delay 500 ms`), is stored by
**Save Current Sequence...** and gives the same flow when imported again.

## Adding, duplicating and removing a step of the flow

**Right-click** a box of the flow (or the space between / below the boxes):

| Menu entry | What it does |
|------------|--------------|
| **Add step before / after [X]...** | opens a dialog for a new box next to *X* (below the last box: **Add step at the end...**) |
| **Add delay before / after [X]...** | asks for the wait in milliseconds (0 - 600000, starts at 100) and adds a box named *Delay* that only waits that long (below the last box: **Add delay at the end...**) |
| **Edit [X]...** | same as double-click |
| **Duplicate [X]** | inserts a copy right after *X* (code `X.2`, title `... (copy)`) |
| **Remove [X]** | takes the box out of the flow after a confirmation (the last box stays) |

The **Add step** dialog asks for a **code** (the badge of the box, at most 8 characters, unique; `S1`, `S2` ... are
suggested), a **name** and an optional **text under the name** (empty: the box shows what it sends). What the
box sends is added with **+ Add step** - a request, a global message, a *Delay* ... - exactly as in the edit
dialog; **OK** is possible once the box has a name and at least one thing to send.

The new box is shown in the flow at once (amber badge, like every box that differs from the sequence it came
from), is run in that place by **Execute**, is stored by **Save Current Sequence...** and comes back with
**Import Sequence...**. **Default** brings the built-in flow back. A box you added can be renamed in its edit
dialog; the boxes that were already there keep their code and name. The wait of a *Delay* box is changed in its
edit dialog (double-click it).

Nothing of this works while a download is running.

## File layout

```json
{
  "format": "stla-dcsd-sequence", "version": 1,
  "name": "my test", "description": "optional",
  "options": { "fingerprint": "00 00 8B 1A 06 03 FF FF FF FF", "functional": true, "p2star_ms": 12000 },
  "stages":  [ { "code": "A", "title": "Preconditions", "steps": [ { "type": "request", "pdu": "31 01 FF 03" } ] } ],
  "cleanup": [ { "type": "request", "pdu": "11 01", "requires": ["in_programming", "!reset_sent"] } ]
}
```

`format`, `version`, `name`, `description`, `options` and `cleanup` are optional.

**Stage:** `code` (1-8 characters, unique, shown in the badge), `title`, `steps`, and optionally
`requires`, `weight` (share of the *Overall Progress* bar, default 1) and `detail` (text of the idle box).

**Options** (all optional): `fingerprint` (hex), `security_level` (odd, e.g. 5), `read_identification`,
`functional`, `fingerprint_before_erase`, `reset_on_failure`, `p2_ms`, `p2star_ms`,
`tester_present_ms`, `functional_gap_ms`.

## Steps

| `type` | Keys | Sends |
|--------|------|-------|
| `functional` | `pdu` | A global message on `0x441`, no response expected. |
| `request` | `pdu`, `expect`, `expect_nrc`, `routine_status`, `what`, `hint`, `informative`, `check`, `detail`, `label` | A physical request and waits for the answer (see below). |
| `security_access` | `level` (default: the page option, 5) | `27 <level>` then `27 <level+1> <key>`; the key comes from the seed-key DLL of the UDS tab. |
| `request_download` | `image`, `address`, `size`, `label` | `34 00 44 <addr> <size>` and remembers the block length. `address` / `size` override the HEX file (to test range checks). |
| `transfer_data` | `image`, `label` | `36 <counter> <data>` until the whole image is sent (needs an earlier `request_download` of the same image). |
| `tester_present` | `action`: `"start"` or `"stop"` | Starts / stops `3E 80` every *Tester Present* ms. |
| `delay` | `ms` | Waits. |

Every step also accepts `requires`. `pdu` and `expect` are hex (`"31 01 FF 03"`, `"0x10 0x03"` and `"1003"` all work).

**`request` keys**

- `expect` - hex the positive response must start with, e.g. `"50 02"`.
- `expect_nrc` - the ECU must refuse with one of these NRCs, e.g. `["24", "33"]` (a positive answer fails the step).
  Excludes `expect` and `informative`.
- `routine_status` - for `31 ..` requests: the answer is `71 <sub> <id> <status>` and `status` has to be `00`.
  `what` / `hint` are the words of the failure message.
- `informative` - a negative response is logged and ignored.
- `check` - a failure means "image not verified": the cleanup will not reset the ECU into it.
- `detail` - text for the box after success; `{data}` is the response after the `expect` prefix.

**Placeholders in `pdu`:** `{fingerprint}`, `{crc32:app}`, `{crc32:driver}`, `{size:app}`, `{addr:app}` (and `driver`).
The images are `driver` (the flash driver) and `app` (the application). A sequence only needs the HEX files it uses.

A request with SID `10` and sub-function `02` marks the ECU as being in the programming session,
SID `11` marks the reset as sent. That is what the cleanup conditions below look at.

## Conditions (`requires`)

A condition or a list of them; `"!name"` negates. For a **stage** a failed condition shows the box as *skipped*,
for a **step** the step is silently left out.

| Condition | True when |
|-----------|-----------|
| `functional` | *Functional network messages* is ticked |
| `identification` | *ECU identification* is ticked |
| `driver` | a flash driver HEX is selected |
| `fingerprint_before_erase` | *Write fingerprint again before erase* is ticked |
| `reset_on_failure` | *Reset ECU after a failure* is ticked |
| `in_programming` | a `10 02` was accepted and no reset was sent since (run-time) |
| `check_failed` | a step marked `check` failed (run-time) |
| `reset_sent` | a request with SID `11` was sent (run-time) |
| `network_prepared` | a `functional` step was sent (run-time) |

## Cleanup

After a failure or Stop the engine runs the `cleanup` steps (only `functional`, `request` and `delay`; answers
are not checked). The built-in cleanup resets the ECU out of the FBL (unless a check routine failed) and
restores the network. A sequence without `cleanup` does nothing after a failure.

## Checking a file

Importing validates everything before anything changes on the page, e.g.:

```
stages[2].steps[1].image: must be one of driver, app (got 'flash')
stages[2].steps[3].pdu: unknown placeholder {fingerprnt} (allowed: {fingerprint}, {crc32:IMG}, ...)
```
