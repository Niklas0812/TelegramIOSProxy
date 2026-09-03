#!/usr/bin/env python3
"""Patch ChatMessageInteractiveFileNode.swift to auto-translate audio transcriptions.

Telegram-iOS release-11.13 renders a voice message's transcription straight from
`transcribedText(message:)` in `ChatMessageInteractiveFileNode.asyncLayout` — the
old `updateIsTranslating` hook this patch used to target no longer exists (the patch
silently did nothing in builds up to 126).

Now, when a finished transcription is rendered:
  - if the message carries a TranslationMessageAttribute (stored by
    AIBackgroundTranslationObserver.translateTranscription / the catch-up scan),
    its English text is displayed instead of the German transcription;
  - otherwise the translation is requested (deduplicated by the observer), and the
    next layout pass shows it.
Voice messages have no caption, so the message's TranslationMessageAttribute can only
be the transcription's translation.
"""
import sys


MARKER = "// AI Translation: auto-translate audio transcription"

OLD = '''                    case let .success(text, isPending):
                        textString = NSAttributedString(string: text, font: textFont, textColor: messageTheme.primaryTextColor)
'''

NEW = '''                    case let .success(text, isPending):
                        // AI Translation: auto-translate audio transcription
                        var aiTranscriptionText = text
                        if AITranslationSettings.enabled && AITranslationSettings.autoTranslateIncoming && !isPending && !text.isEmpty {
                            if let aiTranslation = arguments.message.attributes.first(where: { $0 is TranslationMessageAttribute }) as? TranslationMessageAttribute, !aiTranslation.text.isEmpty {
                                aiTranscriptionText = aiTranslation.text
                            } else {
                                AIBackgroundTranslationObserver.translateTranscription(
                                    messageId: arguments.message.id,
                                    text: text,
                                    peerId: arguments.message.id.peerId,
                                    context: arguments.context
                                )
                            }
                        }
                        textString = NSAttributedString(string: aiTranscriptionText, font: textFont, textColor: messageTheme.primaryTextColor)
'''


def patch_transcription_translation(filepath: str) -> None:
    with open(filepath, "r") as f:
        content = f.read()

    if MARKER in content:
        print("Already patched, skipping.")
        return

    if "import AITranslation" not in content:
        content = content.replace("import UIKit", "import UIKit\nimport AITranslation", 1)
        print("Added import AITranslation")

    count = content.count(OLD)
    if count != 1:
        print(f"FATAL: expected exactly one transcription render site, found {count}")
        print("Audio transcription translation will NOT work.")
        sys.exit(1)

    content = content.replace(OLD, NEW, 1)

    with open(filepath, "w") as f:
        f.write(content)

    print(f"Patched {filepath}: audio transcription auto-translation")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_ChatMessageInteractiveFileNode.swift>")
        sys.exit(1)

    patch_transcription_translation(sys.argv[1])
