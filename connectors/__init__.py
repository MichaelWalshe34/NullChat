from core.models import PLATFORMS
from connectors.twitch import TwitchConnector
from connectors.youtube import YouTubeConnector
from connectors.tiktok import TikTokConnector
from connectors.pipeline import ChatPipeline
from connectors.cache import BoundedMediaCache
from connectors.emotes import EmoteCatalog


def create_pipeline(bus=None, config=None, cache_dir=None):
    return ChatPipeline(config=config, cache_dir=cache_dir)


def create_connectors(bus, pipeline=None):
    connectors = {'twitch': TwitchConnector(bus), 'youtube': YouTubeConnector(bus), 'tiktok': TikTokConnector(bus)}
    for connector in connectors.values():
        connector._pipeline = pipeline
    return connectors


def shutdown_connectors(connectors, pipeline=None):
    for connector in connectors.values():
        connector.stop()
    if pipeline is not None:
        pipeline.close()
