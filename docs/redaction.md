# Redaction

Nothing that identifies the home leaves this machine. Before anything is sent, the gateway:

- **replaces identifiers** with stable typed placeholders such as `<HOST-1>` or `<PERSON-2>`, and puts
  the real names back into answers. Identifiers are the names in `data/private/terms.yaml`, plus
  anything that looks like a private or IPv6 address, a MAC or Zigbee address, an email, an
  Australian phone number or postal address, coordinates, a token or password, a long random-looking
  key or id, or a host on a local name (`.lan`, `.local`, `.home.arpa`, `.ts.net`...), including its port.
- **reports architecture terms** (products, models, how things connect) still in the text. These
  aren't replaced; they hold the job until you approve it (see [Held jobs](jobs.md#held-jobs)).

The term list is read again whenever it changes. Matching ignores case, and `-`, `_` and spaces in a
name match each other, so "render box" is the same as "render-box". Names match whole words only, and
the longest match wins. Words in `ignore` are never replaced. The placeholder map is kept in
`data/private/placeholders.json`, so the same name gets the same placeholder in every job.

It fails closed: if the term list is missing or malformed, or the map can't be saved, nothing is
sent. To see exactly what would go out, without sending or saving anything:

```sh
.venv/bin/dispatcher redact "Ask Robin why render box can't reach fileserver.lan"
docker compose exec dispatcher python -m dispatcher redact "..."  # in the container
```

## Secrets only

The gateway has a second mode for full context, where Claude sees your real setup:
`redact(text, names=False)`. It replaces only:

- **secrets:** tokens, passwords (after a word like `password:`, or in credentials such as
  `https://user:password@host`), API keys and long random strings
- **personal details:** emails, phone numbers, postal addresses and coordinates

Names, network addresses, hosts and architecture go through as they are, and architecture never holds
a job. Placeholders are shared with the full mode, answers are restored the same way, and it fails
closed the same way.

This is a safety net. Secrets and personal details should never be in a request in the first place;
the gateway catches the ones that slip in. Both modes replace them.

The full mode stays the default, and nothing uses the secrets-only mode yet. Plugins and, later,
Claude's tools can use it where your setup is the point. To see what it would send:

```sh
.venv/bin/dispatcher redact --secrets-only "fileserver.lan's password is hunter22, at 12 Smith St"
```

Each `redacted` event in the log says which mode it was, in `mode` (`full` or `secrets`).

## Names from Home Assistant

With `HA_URL` and `HA_TOKEN` set, the dispatcher reads the home's names from Home Assistant on start
and every `DISPATCH_LEARN_HOURS`, and keeps them in `data/private/learned.json`. `terms.yaml` is
never changed; the gateway uses both, and `ignore` applies to learned names too.

| Type | From |
| --- | --- |
| `room`, `floor` | Area and floor names and aliases |
| `device` | Device names, yours first |
| `entity` | Entity friendly names, names you set, aliases and entity ids (`light.robin_lamp`) |
| `person` | People |
| `place` | Zones and the home's name |

Names shorter than 3 characters, or only digits, are skipped. Learned names are never dropped, even
if Home Assistant stops reporting them: it can report less than it has while it starts up, and a
dropped name would leak. If reading fails, the names already learned are kept, and it tries again
in 5 minutes.

```sh
.venv/bin/dispatcher learn --dry-run  # show what would be learned
.venv/bin/dispatcher learn            # learn now
.venv/bin/dispatcher learn --forget   # start afresh, dropping names that are gone
```

`learn` lists one-word names, since some ("Kitchen", "Lamp") may be too generic to replace; add
those to `ignore`.

It errs towards replacing too much: version numbers that look like private addresses, code like
`a::b` that looks like an IPv6 address, or a number before capitalised words ending in a street type
("3 Hours Close") are replaced too. It can't catch a name that isn't in the term list and doesn't
match a pattern, such as a public address, a nickname, a street name without a number, or a street
address written in lowercase ("7 smith street"; a street's name must be capitalised, so "5 km down
the road" isn't taken for one). Add those to `terms.yaml`.