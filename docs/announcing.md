# Announcing

When a `quick`, `think` or `echo` job finishes, its `say` line (or, for `echo`, its result) is spoken
in the room you're in. A failed job says "Sorry, I couldn't get an answer to that"; the reason is in
the job's `error`. The job's `sink` and `announced` record where and when it was said. This needs
`HA_URL`, `HA_TOKEN` and `data/targets.yaml` (see
[config/targets.example.yaml](../config/targets.example.yaml)), which lists every sink and area.

A sink is chosen when the answer is ready, not when you ask:

1. **The override**, `input_select.claude_updates_to` (`DISPATCH_OVERRIDE_ENTITY`), if it's set to a
   sink or an area rather than "Follow me". The dispatcher fills its options from `targets.yaml`
   whenever it connects to Home Assistant (so after Home Assistant restarts too) and whenever the
   file changes, so voice targets always match. Create it in Home Assistant as a dropdown with the
   one option "Follow me".
2. **The area of the satellite you last spoke to**, through that area's preferred sink in `areas`,
   or else the satellite itself. Any command counts, not only those for Claude: the dispatcher
   follows Home Assistant over the websocket and notes each satellite that starts processing a
   command. The last one is kept in `jobs.db`, so it survives restarts of either, and it never
   expires. A satellite not listed in `targets.yaml` has no known area, so the default is used.
3. **The default** sink.

During `quiet_hours`, if set, anything that would make a sound goes to the quiet sink instead,
usually a plain phone notification.

If Home Assistant refuses the sink chosen this way, such as a soundbar whose integration can't
play media, the answer is tried once more on the satellite you last spoke to, or else the default,
so it isn't lost. A fallback is never louder than quiet hours allow, and a sink asked for by name
gets no fallback. Both are logged: `announce_failed` for the sink that refused, `announce_fallback`
for where it went instead, then `announced` with `fell_back_from`.

| Kind | How it's said |
| --- | --- |
| `satellite` | `assist_satellite.announce` |
| `media_player` | `tts.speak` through the `tts` entity; with `announce: true`, `media_player.play_media` as an announcement, which ducks and resumes what's playing |
| `phone` | A companion-app notification that the phone reads aloud (Android) |
| `notify` | A plain notification |

Anything else can use the same routing, such as a Home Assistant automation that should speak
"wherever I am":

```sh
curl -X POST localhost:11437/announce -d '{"message": "The washing is done"}'
# On one sink, alias or area; the override and quiet hours don't apply
curl -X POST localhost:11437/announce -d '{"message": "Testing", "sink": "Study"}'
```

It answers `{"sink": ..., "reason": ...}`, where the reason is `override`, `area`, `satellite`,
`default`, `quiet`, `asked` or `fallback`. `title` sets a `notify` sink's notification title (default "Claude").
It answers 404 for an unknown sink, 503 if announcing isn't set up or `targets.yaml` is wrong, and
502 if Home Assistant refused or couldn't be reached. Apart from the one fallback above, an
announcement that fails isn't tried again.