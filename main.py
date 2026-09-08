import os
import pickle
from typing import Any, cast
import json
from pprint import pformat
import re
import logging
import sys

import atproto
from slack_bolt import App
from slack_sdk.errors import SlackApiError
from slack_bolt.adapter.socket_mode import SocketModeHandler
import requests
from redis import Redis
import pyvips  # type: ignore

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
logger.addHandler(logging.StreamHandler(sys.stderr))

PERMITTED_SUBTYPES = {"message_replied", "thread_broadcast", "file_share"}

MENTION_RE = re.compile(r"<(.*?)>")

INTRO = f"""Liveblog started. All messages in this channel will now be posted to <https://bsky.app/profile/{os.getenv('BSKY_USER')}>.

Special interactions:
* Replies to a thread won't be posted, unless the message starts with "R:" or "also send to channel" is ticked - those will be quote-posted.
* Start a message with "I:" to skip posting it.
"""


class RKEYS:
    """
    All Redis keys used by the app.
    """

    @classmethod
    def channel(cls, ch):
        return f"bsblog:ch:{ch}"

    @classmethod
    def msg_post_ids(cls, ch):
        return f"bsblog:msg_post_ids:{ch}"

    users_cache = "users_cache"


slack_app = App(token=os.getenv("SLACK_BOT_TOKEN"))
bsky = atproto.Client("https://bsky.social")
redis = Redis()


def safe_cast[T](typ: type[T], val: Any) -> T:
    if not isinstance(val, typ):
        raise TypeError(f"Safe cast failed for {typ}: {val}")
    return cast(typ, val)  # ty:ignore[invalid-type-form]


def handle_message(message: dict[str, object]):
    logger.debug("Message: %s", pformat(message))
    try:
        if "subtype" in message and message["subtype"] not in PERMITTED_SUBTYPES:
            logger.info("Skipping %s: subtype %s", message["ts"], message["subtype"])
            return
        if redis.hget(RKEYS.channel(message["channel"]), "active") != b"true":
            logger.info("Skipping %s: inactive", message["ts"])
            return

        text = safe_cast(str, message["text"])

        if (
            message.get("thread_ts")
            and message.get("subtype") != "thread_broadcast"
            and (not text.lower().startswith("r:"))
        ):
            logger.info("Skipping %s: thread reply", message["ts"])
            return
        if text.lower().startswith("i:"):
            logger.info("Skipping %s: ignore prefix", message["ts"])
            return
        if message.get("subtype") == "thread_broadcast" and cast(dict, message["root"])["text"].lower().startswith("i:"):
            logger.info("Skipping %s: reply to prefix-ignored", message["ts"])
            return

        user_id = cast(str, message["user"])
        user_info = redis.hget(RKEYS.users_cache, user_id)
        if user_info is not None:
            user_info = pickle.loads(safe_cast(bytes, user_info))
        else:
            user_info = slack_app.client.users_info(user=user_id)["user"]
            redis.hset(RKEYS.users_cache, user_info["id"], pickle.dumps(user_info))  # ty:ignore[invalid-argument-type] - bytes are OK
        name = user_info["real_name"].split(" ")[0]  # FIXME: BAAD

        embed = None
        if (files := message.get("files")):
            images = [file for file in safe_cast(list, files) if file["mimetype"].startswith("image/")]
            if len(images) > 0:
                attach = images[0]
                url = attach["url_private_download"]
                with requests.get(safe_cast(str, url), headers={
                    "Authorization": f"Bearer {os.getenv('SLACK_BOT_TOKEN')}"
                }) as res:
                    res.raise_for_status()
                    size_max = 2000
                    quality = 95
                    while True:
                        if size_max < 0:
                            raise RuntimeError(f"Could not compress image to sufficiently small size (last {len(img_data_final)})")
                        logger.info("Compressing image to max dimens %d and Q %d", size_max, quality)
                        img = cast(pyvips.Image, pyvips.Image.new_from_buffer(res.content, options=""))
                        if img.width > size_max or img.height > size_max:
                            scale_factor = size_max / max(img.width, img.height)
                            img = img.resize(scale=scale_factor)
                        img_data_final = img.write_to_buffer(".jpg", Q=quality)
                        logger.info("Compressed size: %d", len(img_data_final))
                        if len(img_data_final) < 1000000:
                            break
                        quality -= 5
                        size_max -= 200
                    blob_res = bsky.upload_blob(img_data_final)
                    embed = atproto.models.AppBskyEmbedImages.Main(
                        images=[
                            atproto.models.AppBskyEmbedImages.Image(
                                image=blob_res.blob, alt=""
                            )
                        ]
                    )

        if message.get("subtype") == "thread_broadcast":
            orig = safe_cast(str, message["thread_ts"])
            orig_post = redis.hget(RKEYS.msg_post_ids(message["channel"]), orig)
            if orig_post:
                data = json.loads(safe_cast(bytes, orig_post).decode("utf-8"))
                embed = atproto.models.AppBskyEmbedRecord.Main(
                    record=atproto.models.ComAtprotoRepoStrongRef.Main(
                        cid=data["cid"], uri=data["uri"]
                    )
                )

        def handle_mention(match: re.Match[str]) -> str:
            content = match.group(1)
            if content.startswith("#C"):
                # channel mention
                raise Exception(f"Message contained {match.group(0)} - cannot handle")
            elif content.startswith("@U") or content.startswith("@W"):
                # user mention
                mentioned_uid = content.replace("@", "")
                mentioned_info = redis.hget(RKEYS.users_cache, user_id)
                if mentioned_info is not None:
                    mentioned_info = pickle.loads(safe_cast(bytes, mentioned_info))
                else:
                    mentioned_info = slack_app.client.users_info(user=mentioned_uid)[
                        "user"
                    ]
                    redis.hset(
                        RKEYS.users_cache, mentioned_uid, pickle.dumps(mentioned_info)  # ty:ignore[invalid-argument-type] - bytes are OK
                    )
                assert mentioned_info is not None
                return "@" + mentioned_info["real_name"].split(" ")[0]
            elif content.startswith("!subteam"):
                # user group mention
                raise Exception(f"Message contained {match.group(0)} - cannot handle")
            elif content.startswith("!"):
                # special mention (here/channel/everyone)
                raise Exception(f"Message contained {match.group(0)} - cannot handle")
            else:
                # URL
                return content

        text = MENTION_RE.sub(handle_mention, text)

        post_text = f"{name}: {text}"
        res = bsky.send_post(post_text, embed=embed)
        redis.hset(
            RKEYS.msg_post_ids(message["channel"]),
            safe_cast(str, message["ts"]),
            json.dumps({"cid": res.cid, "uri": res.uri}),
        )
    except Exception as e:
        logger.warning("Message processing failed", exc_info=e)
        slack_app.client.reactions_add(
            channel=safe_cast(str, message["channel"]),
            timestamp=safe_cast(str, message["ts"]),
            name="exclamation",
        )


@slack_app.command("/liveblog")
def setup(ack, say, command):
    ack()
    request = command["text"].split(" ")[0]
    chan = command["channel_id"]
    if request == "start":
        redis.hset(RKEYS.channel(chan), "active", "true")
        try:
            say(INTRO)
        except SlackApiError as e:
            if e.response["error"] == "not_in_channel":
                slack_app.client.conversations_join(channel=chan)
                say(INTRO)
            else:
                raise
        slack_app.event("message", matchers=[lambda msg: msg.get("channel") == chan])(
            handle_message
        )
    elif request == "stop":
        redis.hset(RKEYS.channel(chan), "active", "false")
        say("Liveblog stopped")


def main():
    bsky.login(os.getenv("BSKY_USER"), os.getenv("BSKY_PASSWORD"))
    handler = SocketModeHandler(slack_app, app_token=os.getenv("SLACK_APP_TOKEN"))
    print("Hello from bluesky-slack-liveblogger!")
    seen = set()
    for key in redis.scan_iter("bsblog:ch:*"):
        # https://redis.io/docs/latest/commands/scan/
        # A given element may be returned multiple times.
        if key in seen:
            continue
        if redis.hget(key, "active") != b"true":
            continue
        channel_id = key.decode("ascii").split(":")[2]
        slack_app.message(r".*")(handle_message)
        logger.info(f"Subscribed to {channel_id}")
    # This blocks this thread, so must be last
    handler.start()


if __name__ == "__main__":
    main()
