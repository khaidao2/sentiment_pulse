# Seed ytu-staging Odoo for the agent (KAN-26) and its Discuss chat (KAN-29). Run in
# `odoo shell -d ytu_odoo` with YTU_WORKSPACE_ID set and ytu_discuss installed; idempotent except
# for the API keys:
# - service user `ytu-agent-staging` (internal, no password: it signs in only with its API key),
#   linked to the workspace through ytu.commerce.service;
# - one ytu.commerce.sku per Velura SKU in YTU_SKUS (space-separated), on_hand 20, plus
#   YTU-TEST-1 with 5 units for the gateway integration test; existing stock is left alone;
# - with ROTATE_KEY=1, a new `rpc` API key for the service user, printed once as `KEY=<key>` for
#   the caller to seal; older keys of that user are removed. Nothing else prints it;
# - the private channel `YTU chat`, its ytu.discuss.stream for the workspace, and the user
#   `ytu-chat-staging` (internal, no password) that the adapter polls with. Its partner is the
#   name replies appear under. Logins in CHAT_AUTHORS (space-separated, existing users) are added
#   to the channel and opted in; only their messages reach the agent, and nobody is removed;
# - with OUT=<path>, a new `rpc` API key for the chat user, written only to that file (mode 0600);
#   older keys of that user are removed.
#
# - with NOTICE_ROLES (space-separated approver roles), one notice stream per role: a private
#   channel `YTU thông báo · <role>`, its ytu.discuss.stream, and its own service user
#   `ytu-notice-<role>-staging` (internal, no password), since the adapter never shares a key
#   between streams. Logins in NOTICE_MEMBERS join every notice channel. With NOTICE_OUT=<dir>,
#   a new `rpc` key per role is written to <dir>/<role> (mode 0600), older keys removed.
#   NOTICE_OK prints each role's stream id (adapter YTU_NOTICE_STREAM_<ROLE>).
#
# CHAT_OK prints the channel id (agent YTU_CHAT_CHANNEL_ID) and stream id (adapter
# YTU_CHAT_STREAM). In the cluster, from the repository root:
#   kubectl -n ytu-staging exec -i deploy/odoo -- env \
#     YTU_WORKSPACE_ID=<uuid> OUT=/tmp/chat-api-key CHAT_AUTHORS='<login> ...' \
#     odoo shell --config=/etc/odoo/odoo.conf -d ytu_odoo --no-http \
#     < scripts/ytu_staging_odoo_seed.py
import os

from odoo import Command

env = globals()["env"]  # odoo shell injects the environment
workspace = os.environ["YTU_WORKSPACE_ID"]
Users = env["res.users"].sudo()
Keys = env["res.users.apikeys"].sudo()


def service_user(login, name):
    found = Users.with_context(active_test=False).search([("login", "=", login)], limit=1)
    return found or Users.create(
        {
            "name": name,
            "login": login,
            "group_ids": [Command.set([env.ref("base.group_user").id])],
        }
    )


def new_key(owner, name):
    """Replace every API key of `owner` with one new `rpc` key."""
    Keys.search([("user_id", "=", owner.id)]).unlink()
    return Keys.with_user(owner).sudo()._generate(scope="rpc", name=name, expiration_date=False)


user = service_user("ytu-agent-staging", "YTU agent (staging)")
Service = env["ytu.commerce.service"].sudo()
if not Service.search([("workspace", "=", workspace)]):
    Service.create({"workspace": workspace, "user_id": user.id})

Sku = env["ytu.commerce.sku"].sudo()
codes = os.environ.get("YTU_SKUS", "").split()
existing = set(Sku.search([("workspace", "=", workspace)]).mapped("code"))
stock = dict.fromkeys(codes, 20)
stock["YTU-TEST-1"] = 5
Sku.create(
    [
        {"workspace": workspace, "code": c, "on_hand": n}
        for c, n in stock.items()
        if c not in existing
    ]
)

chat_user = service_user("ytu-chat-staging", "YTU assistant (staging)")
Stream = env["ytu.discuss.stream"].sudo()
stream = Stream.search([("service_user_id", "=", chat_user.id)])
if stream and stream.workspace != workspace:
    raise SystemExit("the chat user already serves another workspace")
authors = Users.browse()
for login in os.environ.get("CHAT_AUTHORS", "").split():
    author = Users.search([("login", "=", login)])
    if not author:
        raise SystemExit(f"CHAT_AUTHORS: no active user {login!r}")
    authors |= author
if not stream:
    channel = env["discuss.channel"].sudo().create({"name": "YTU chat", "channel_type": "group"})
    stream = Stream.create(
        {"workspace": workspace, "channel_id": channel.id, "service_user_id": chat_user.id}
    )
stream.write({"author_user_ids": [Command.link(a.id) for a in authors]})
Member = env["discuss.channel.member"].sudo()
for partner in (chat_user | authors).partner_id:
    if not Member.search_count(
        [("channel_id", "=", stream.channel_id.id), ("partner_id", "=", partner.id)]
    ):
        Member.create({"channel_id": stream.channel_id.id, "partner_id": partner.id})

if os.environ.get("ROTATE_KEY") == "1":
    print(f"KEY={new_key(user, 'ytu-agent staging')}")
out = os.environ.get("OUT")
if out:
    # Written before the commit: if the write fails, the old key stays valid.
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(new_key(chat_user, "ytu-discuss-adapter staging"))
notice_streams = {}
members = Users.browse()
for login in os.environ.get("NOTICE_MEMBERS", "").split():
    member = Users.search([("login", "=", login)])
    if not member:
        raise SystemExit(f"NOTICE_MEMBERS: no active user {login!r}")
    members |= member
notice_out = os.environ.get("NOTICE_OUT")
for role in os.environ.get("NOTICE_ROLES", "").split():
    slug = role.replace("_", "-")
    notifier = service_user(f"ytu-notice-{slug}-staging", f"YTU thông báo {role} (staging)")
    found = Stream.search([("service_user_id", "=", notifier.id)])
    if found and found.workspace != workspace:
        raise SystemExit(f"the {role} notice user already serves another workspace")
    if not found:
        channel = env["discuss.channel"].sudo().create(
            {"name": f"YTU thông báo · {role}", "channel_type": "group"}
        )
        found = Stream.create(
            {"workspace": workspace, "channel_id": channel.id, "service_user_id": notifier.id}
        )
    for partner in (notifier | members).partner_id:
        if not Member.search_count(
            [("channel_id", "=", found.channel_id.id), ("partner_id", "=", partner.id)]
        ):
            Member.create({"channel_id": found.channel_id.id, "partner_id": partner.id})
    if notice_out:
        fd = os.open(os.path.join(notice_out, role), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(new_key(notifier, f"ytu-discuss-adapter notices {role}"))
    notice_streams[role] = found.id
env.cr.commit()
print(f"SEED_OK user={user.id} skus={Sku.search_count([('workspace', '=', workspace)])}")
print(
    f"CHAT_OK channel_id={stream.channel_id.id} stream_id={stream.id}"
    f" authors={len(stream.author_user_ids)} key_file={out or '-'}"
)
if notice_streams:
    print("NOTICE_OK " + " ".join(f"{role}={sid}" for role, sid in notice_streams.items()))
