# ai_fleet_skills

Fleet skill federation — **one GitHub repo**, per-machine contributor directories.

| Path | Who uploads |
|------|-------------|
| `contributors/darkhero/` | darkhero PC · `ai_darkhero` curator |
| `contributors/scar3/` | scar3 PC · `ai_scar3` curator |
| `contributors/altos/` | altos PC · `ai_altos` follower |

Each node writes only its own `contributors/<node>/` directory. Fleet receipts
read the contributor manifests directly, avoiding a multi-writer root manifest.

## Commands

```powershell
# darkhero (the only publisher)
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_link.exe skill-github push --node ai_darkhero

# scar3 / altos (follow the published package and report)
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe fames follow --host <scar3|altos>
```

Local canonical SSOT remains `%AI_WORKSPACE%\_skill\fleet-skills\`.

This repository is public: no project messages and no key packs, sealed or not, belong here.
