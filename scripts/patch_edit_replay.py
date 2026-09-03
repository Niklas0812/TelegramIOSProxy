#!/usr/bin/env python3
"""Patch AccountStateManagementUtils.swift: keep TranslationMessageAttribute on outgoing edits.

When the server echoes an edited message (`updateEditMessage` → replayFinalState
`.EditMessage`), Telegram rebuilds the message from the server version and only
carries the local TranslationMessageAttribute over when the TEXT DID NOT CHANGE.
For an edit made through patch_edit_message.py the text always changes (English →
new German), so the attribute — which patch_edit_message.py had just updated to the
new English — would be dropped and the operator's own bubble would fall back to
German until the catch-up re-translated it.

This carries the attribute over for OUTGOING messages whose text changed, when the
server version carries none. Incoming messages are untouched: an edited customer
message must be re-translated, and the catch-up does that once the attribute is gone.
"""
import sys


MARKER = "// AI Translation: preserve translation attribute on outgoing edits"

ANCHOR = '''                    if previousMessage.text == message.text {
                        let previousEntities = previousMessage.textEntitiesAttribute?.entities ?? []
'''

INSERT = '''                    // AI Translation: preserve translation attribute on outgoing edits
                    if previousMessage.text != message.text, !previousMessage.flags.contains(.Incoming), message.attributes.firstIndex(where: { $0 is TranslationMessageAttribute }) == nil, let aiTranslation = previousMessage.attributes.first(where: { $0 is TranslationMessageAttribute }) as? TranslationMessageAttribute, !aiTranslation.text.isEmpty {
                        updatedAttributes.append(aiTranslation)
                    }
                    
'''


def patch_edit_replay(filepath: str) -> None:
    with open(filepath, "r") as f:
        content = f.read()

    if MARKER in content:
        print("Already patched, skipping.")
        return

    count = content.count(ANCHOR)
    if count != 1:
        print(f"FATAL: expected exactly one .EditMessage text-comparison anchor, found {count}")
        print("Translation attribute will be lost after outgoing edits.")
        sys.exit(1)

    content = content.replace(ANCHOR, INSERT + ANCHOR, 1)

    with open(filepath, "w") as f:
        f.write(content)

    print(f"Patched {filepath}: TranslationMessageAttribute preserved through outgoing edit replay")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_AccountStateManagementUtils.swift>")
        sys.exit(1)

    patch_edit_replay(sys.argv[1])
