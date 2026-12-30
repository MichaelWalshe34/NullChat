from __future__ import annotations

from PySide6.QtWidgets import QFrame, QVBoxLayout

from core.models import ChatMessage
from ui.theme import build_stylesheet


class AppearancePreview(QFrame):
    def __init__(self, appearance, parent=None):
        super().__init__(parent, objectName="previewShell")
        # Import after the overlay module is loaded; the preview shares its literal delegate.
        from ui.overlay import build_feed
        self.feed, self.model, self.delegate = build_feed(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(3, 4, 3, 4)
        layout.addWidget(self.feed)
        self.feed.setMinimumHeight(185)
        self.feed.setAccessibleName("Sample Twitch, YouTube and TikTok chat")
        self.model.replace([
            ChatMessage("preview-1", "twitch", "Nova", "Welcome in, chat!", 1735500000, badges=["VIP"]),
            ChatMessage("preview-2", "youtube", "Mira", "@Nova, how is the stream going?", 1735500005,
                        highlights=["mention", "question"]),
            ChatMessage("preview-3", "tiktok", "Echo", "What are we playing next?", 1735500006,
                        highlights=["question"]),
            ChatMessage("preview-4", "twitch", "Byte", "Keep spoilers out of chat.", 1735500008,
                        badges=["Mod"], highlights=["moderator"]),
            ChatMessage("preview-5", "youtube", "Orbit", "Thanks for subscribing!", 1735500010,
                        event_type="subscription", highlights=["subscription"]),
            ChatMessage("preview-6", "twitch", "Pixel", "Dropped by with a raid!", 1735500012,
                        event_type="raid", highlights=["raid"]),
        ])
        self.set_appearance(appearance)

    def set_appearance(self, appearance):
        self.setStyleSheet(build_stylesheet(appearance))
        self.delegate.set_appearance(appearance)
