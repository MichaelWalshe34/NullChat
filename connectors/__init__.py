from core.models import PLATFORMS
from connectors.twitch import TwitchConnector
from connectors.youtube import YouTubeConnector
from connectors.tiktok import TikTokConnector


def create_connectors(bus):
    return {'twitch': TwitchConnector(bus), 'youtube': YouTubeConnector(bus), 'tiktok': TikTokConnector(bus)}


def shutdown_connectors(connectors):
    for connector in connectors.values():
        connector.stop()
