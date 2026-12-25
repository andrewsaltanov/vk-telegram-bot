
#!/usr/bin/env python3
"""Offline, metadata-only Telegram migration check. Does not edit files/call APIs."""
import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from dotenv import dotenv_values
from topic_bindings import read_db_metadata,plan_bindings,TopicBindingError


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",default="data/bot.db")
    parser.add_argument("--communities",default="communities.json")
    parser.add_argument("--env",default=".env")
    parser.add_argument("--legacy-group-id",type=int,help="Explicit operator attestation for this check only")
    parser.add_argument("--allow-channel-rebind",action="store_true",help="Preview explicit verified channel correction; no write")
    parser.add_argument("--allow-new-topic-bindings",action="store_true")
    args=parser.parse_args()
    yes=lambda v:str(v or "").strip().lower() in ("1","true","yes")
    try:
        env=dotenv_values(args.env)
        cfg=json.loads(Path(args.communities).read_text(encoding="utf-8"))
        config=SimpleNamespace(
            GROUP_ID=int(env["GROUP_ID"]),
            LEGACY_FORUM_GROUP_ID=args.legacy_group_id or (int(env["LEGACY_FORUM_GROUP_ID"]) if env.get("LEGACY_FORUM_GROUP_ID") else None),
            ALLOW_CHANNEL_REBIND=args.allow_channel_rebind or yes(env.get("ALLOW_CHANNEL_REBIND")),
            ALLOW_NEW_TOPIC_BINDINGS=args.allow_new_topic_bindings or yes(env.get("ALLOW_NEW_TOPIC_BINDINGS")),
            COMMUNITIES=[SimpleNamespace(group_id=int(r["group_id"]),channel_id=int(r["channel_id"]),name="",
                published_topic_id=int(r["published_topic_id"]) if r.get("published_topic_id") is not None else None,
                suggested_topic_id=int(r["suggested_topic_id"]) if r.get("suggested_topic_id") is not None else None) for r in cfg],
        )
        rows,group,active,pending=read_db_metadata(args.db)
        configured={r.group_id:r.channel_id for r in config.COMMUNITIES}
        print(f"Configured GROUP_ID={config.GROUP_ID}; database binding={group if group is not None else 'legacy/unknown'}")
        print("VK | Published topic | Suggested topic | Watermarks (published/suggested) | DB channel | Config channel | Active queue")
        for r in rows:
            print(f"{r['vk_id']} | {r['published_topic_id']} | {r['suggested_topic_id']} | {r['last_post_id']}/{r['last_suggest_id']} | {r['channel_id']} | {configured.get(r['vk_id'],'missing')} | {active.get(r['vk_id'],0)}")
        plan=plan_bindings(config,rows,group,active,pending)
        print(f"Offline preflight OK: {len(plan['proposed'])} communities, {2*len(plan['proposed'])} exact existing topic IDs.")
        print("No files modified, no Telegram/VK API calls. Live topic and channel validation still required on controlled startup.")
        return 0
    except TopicBindingError as exc:
        print(f"REFUSED: {exc}",file=sys.stderr)
        return 2
    except Exception as exc:
        # Never echo dotenv contents, JSON/token data or raw exception messages.
        print(f"REFUSED: could not read valid migration metadata ({type(exc).__name__}). Check config paths and ID fields.",file=sys.stderr)
        return 2


if __name__=="__main__":
    raise SystemExit(main())
