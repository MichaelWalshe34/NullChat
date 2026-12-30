import os
import time
from core.bus import ChatEventBus
from connectors import create_connectors, create_pipeline, shutdown_connectors


def main():
    bus = ChatEventBus()
    emotes_enabled = os.getenv('NULLCHAT_LIVE_EMOTES') == '1' and bool(os.getenv('NULLCHAT_LIVE_TWITCH_CHANNEL'))
    pipeline = create_pipeline(bus) if emotes_enabled else None
    if pipeline:
        pipeline.set_emote_providers({'twitch': True, '7tv': True, 'bttv': True, 'ffz': True})
    connectors = create_connectors(bus, pipeline)
    inputs = {
        'twitch': (os.getenv('NULLCHAT_LIVE_TWITCH_CHANNEL'), os.getenv('NULLCHAT_LIVE_TWITCH_OAUTH')),
        'youtube': (os.getenv('NULLCHAT_LIVE_YOUTUBE_VIDEO'), os.getenv('NULLCHAT_LIVE_YOUTUBE_API_KEY')),
        'tiktok': (os.getenv('NULLCHAT_LIVE_TIKTOK_USER'), None),
    }
    started = set()
    try:
        for platform, (channel, secret) in inputs.items():
            if channel and (platform != 'youtube' or secret):
                connectors[platform].start(channel, secret)
                started.add(platform)
        if started:
            time.sleep(float(os.getenv('NULLCHAT_LIVE_DURATION_SECONDS', '15')))
        messages = bus.get_recent_messages()
        for platform, (channel, _) in inputs.items():
            status = connectors[platform].status
            count = sum(message.platform == platform for message in messages)
            result = 'SKIPPED (missing credentials)' if platform == 'youtube' and channel and not inputs[platform][1] else 'SKIPPED' if not channel else 'LIVE_VERIFIED' if status.state == 'connected' else 'FAILED'
            print(f'{platform}: {result} status={status.state} detail={status.detail} messages={count}')
        if pipeline:
            print('emotes:', pipeline.emote_provider_status())
    finally:
        shutdown_connectors(connectors, pipeline)


if __name__ == '__main__':
    main()
