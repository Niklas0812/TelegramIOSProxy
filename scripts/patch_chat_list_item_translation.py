#!/usr/bin/env python3
"""Patch ChatListItem.swift so the TRANSLATED preview text is used in the entity path too.

Telegram's chat-list row renderer picks its preview text through three branches:

  1. `!message.text.isEmpty && entities.count > 0`  -> renders RAW `message.text`
  2. `spoilers != nil || customEmojiRanges != nil`  -> renders `messageText`
  3. else                                           -> renders `messageText`

`messageText` is the value produced by `chatListItemStrings()`, which
`patch_chat_list_strings.py` already patches to return the English translation
(TranslationMessageAttribute, or the quick-reply cache). Branches 2 and 3
therefore show English. Branch 1 does NOT: it declares its own local
`messageText = message.text` and renders the untranslated source.

Branch 1 is taken whenever the message carries ANY formatting entity - the
entity list is pre-filtered a few lines above to Spoiler / CustomEmoji /
Strikethrough / Underline / Italic / Bold. Quick-reply templates are formatted
sales scripts, so they always land in branch 1 and the "/" shortcut list showed
GERMAN even though the English translation was cached and correct
(verified 2026-09-07: backend cache + `QR-SCAN OK` both had it).

Upstream has its own translation lookup right there, but it is permanently
disabled by `if !"".isEmpty` (always false), so it never runs.

This patch replaces that dead condition with a real one:
  - prefer the message's TranslationMessageAttribute,
  - else the quick-reply English cache (`quickReplyTranslations[message.id]`),
  - and DROP the entities when a translation is used, because entity ranges are
    offsets into the ORIGINAL text and would style/crop the wrong characters of
    the translated string. Branch 3 renders without entities for the same reason.
"""
import sys


MARKER = "// AI Translation: use the translated preview in the entity path"

OLD = """                            if !"".isEmpty, let translation = message.attributes.first(where: { $0 is TranslationMessageAttribute }) as? TranslationMessageAttribute, !translation.text.isEmpty {
                                messageText = translation.text
                                entities = translation.entities
                            }
"""

NEW = """                            // AI Translation: use the translated preview in the entity path
                            // (upstream's own branch here is dead code: `if !"".isEmpty`).
                            // Entities are dropped because their ranges index the ORIGINAL
                            // text and would corrupt the translated string.
                            if let aiTranslation = message.attributes.first(where: { $0 is TranslationMessageAttribute }) as? TranslationMessageAttribute, !aiTranslation.text.isEmpty {
                                messageText = aiTranslation.text
                                entities = []
                            } else if let aiQuickReply = AIBackgroundTranslationObserver.quickReplyEnglish(id: message.id, text: message.text), !aiQuickReply.isEmpty {
                                messageText = aiQuickReply
                                entities = []
                            }
"""


def patch_chat_list_item(filepath: str) -> None:
    with open(filepath, "r") as f:
        content = f.read()

    if MARKER in content:
        print("Already patched, skipping.")
        return

    if "import AITranslation" not in content:
        inserted = False
        for anchor in ("import TelegramCore", "import Postbox", "import Display", "import UIKit"):
            if anchor + "\n" in content:
                content = content.replace(anchor + "\n", anchor + "\nimport AITranslation\n", 1)
                print(f"Added import AITranslation after {anchor}")
                inserted = True
                break
        if not inserted:
            print("FATAL: no import anchor found in ChatListItem.swift")
            sys.exit(1)

    count = content.count(OLD)
    if count != 1:
        print(f"FATAL: expected exactly one disabled translation branch, found {count}")
        print("The '/' quick reply list and formatted chat previews will stay untranslated.")
        sys.exit(1)

    content = content.replace(OLD, NEW, 1)

    with open(filepath, "w") as f:
        f.write(content)

    print(f"Patched {filepath}: entity path now renders the translated preview")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_ChatListItem.swift>")
        sys.exit(1)

    patch_chat_list_item(sys.argv[1])
