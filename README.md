# ai_fleet_skills

Fleet skill federation — **one GitHub repo**, per-machine contributor directories.

| Path | Who uploads |
|------|-------------|
| `contributors/darkhero/` | darkhero PC · `ai_darkhero` curator |
| `contributors/scar3/` | scar3 PC · `ai_scar3` curator |
| `contributors/altos/` | altos PC · `ai_altos` follower |

Each node writes only its own `contributors/<node>/` directory. Fleet receipts
read the contributor manifests directly, avoiding a multi-writer root manifest.

Local canonical SSOT remains `%AI_WORKSPACE%\_skill\fleet-skills\`.

This repository is public: no project messages and no key packs, sealed or not, belong here.
