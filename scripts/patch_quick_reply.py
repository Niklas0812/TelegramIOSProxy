#!/usr/bin/env python3
"""Patch ChatControllerLoadDisplayNode.swift to handle Quick Reply shortcuts.

Telegram Premium's Quick Reply feature calls `sendMessageShortcut()` which sends
via the server API directly (messages.sendQuickReplyMessages), bypassing all local
translation patches.

Quick reply templates are authored in GERMAN on the account, i.e. already in the
recipient's language. They are therefore sent **VERBATIM** — this path makes no
/translate call at all:

  - the recipient gets the template exactly as written, including its formatting;
  - the operator still reads English, because the English produced by
    `AIBackgroundTranslationObserver.translateQuickReplyTemplates()` is attached to
    the sent message as a `TranslationMessageAttribute`, so the local bubble (and
    the chat-list preview) render in English;
  - the "/" dropdown shows the same cached English.

History: until build 129 this path fed the cached ENGLISH into
`AIOutgoingMessageQueue` and translated it back EN->DE on every send. That round
trip regenerated the German instead of reproducing it — the outgoing prompt writes
in lowercase teen-texting style, so "Ich schicke dir dein Fake Check ..." went out
as "ich schick dir deinen fake check ...", and "Freunde und Familie" came back as
English "friends and family". Sending verbatim removes the round trip entirely.

Ordering: templates still go through `AIOutgoingMessageQueue.enqueueReady()` (which
skips translation but keeps the per-peer FIFO), so a template cannot overtake an
earlier typed message that is still waiting on its translation.

Claim guard: because this path no longer calls /translate, the pre-flight /claim
call is now the ONLY claim check here, so it BLOCKS instead of being
fire-and-forget. `applyClaimGuard()` returns .allowed for bot chats and peer
777000, and .networkError (fail-open) when the backend is unreachable.

Paths:
  - Text template (with or without media) -> verbatim enqueue + English attribute
  - Media-only template (empty text)      -> verbatim enqueue, no attribute
  - Translation off / bot chat / non-whitelisted chat / empty view
                                          -> native sendMessageShortcut() (also verbatim)
"""
import sys


def patch_quick_reply(filepath: str) -> None:
    with open(filepath, "r") as f:
        content = f.read()

    if "AI Translation: intercept quick reply" in content:
        print("Already patched, skipping.")
        return

    old_code = "self.context.engine.accountData.sendMessageShortcut(peerId: peerId, id: shortcutId)"

    if old_code not in content:
        print("FATAL: Could not find sendMessageShortcut call in ChatControllerLoadDisplayNode.swift")
        print("Quick reply handling will NOT be installed.")
        sys.exit(1)

    new_code = """// AI Translation: intercept quick reply
            // Templates are authored in GERMAN and are sent VERBATIM — no /translate
            // call on this path. The operator still reads English locally via the
            // TranslationMessageAttribute attached below.
            let _ = (self.context.account.viewTracker.quickReplyMessagesViewForLocation(quickReplyId: shortcutId)
            |> take(1)
            |> deliverOnMainQueue).start(next: { [weak self] view, _, _ in
                guard let self = self else { return }

                let aiPeerId64 = peerId.id._internalGetInt64Value()
                AILogger.log("OUT-PATH [quick-reply]: peer=\\(aiPeerId64) entries=\\(view.entries.count)")

                // Claim guard — BLOCKING. This path makes no /translate call, so this
                // is the only place the claim can be enforced. applyClaimGuard()
                // returns .allowed for bot chats / peer 777000 and .networkError
                // (fail-open) if the backend is unreachable.
                let _ = (AITranslationService.shared.applyClaimGuard(chatId: peerId, context: self.context)
                |> deliverOnMainQueue).start(next: { [weak self] aiClaimResult in
                    guard let self = self else { return }

                    if case let .blocked(aiClaimedBy) = aiClaimResult {
                        AILogger.log("POPUP SHOWN: quick reply blocked — target claimed by \\(aiClaimedBy)")
                        self.present(UndoOverlayController(
                            presentationData: self.presentationData,
                            content: .info(title: nil, text: "This user was already claimed by someone else!", timeout: 5.0, customUndoText: nil),
                            elevatedLayout: true,
                            action: { _ in return false }
                        ), in: .current)
                        return
                    }

                    // Translation off for this chat, or nothing to iterate: let Telegram
                    // send the shortcut natively. That is verbatim German too.
                    if !AITranslationSettings.enabled
                        || AIBackgroundTranslationObserver.botChatIds.contains(aiPeerId64)
                        || (!AITranslationSettings.enabledChatIds.isEmpty && !AITranslationSettings.enabledChatIds.contains(aiPeerId64))
                        || view.entries.isEmpty {
                        AILogger.log("QR-SEND NATIVE: peer=\\(aiPeerId64) shortcut=\\(shortcutId)")
                        self.context.engine.accountData.sendMessageShortcut(peerId: peerId, id: shortcutId)
                        return
                    }

                    let threadId = self.chatLocation.threadId

                    for entry in view.entries {
                        let msg = entry.message
                        let storedText = msg.text
                        let mediaRef: AnyMediaReference? = msg.media.first.flatMap { AnyMediaReference.standalone(media: $0) }
                        let cachedEnglish = AIBackgroundTranslationObserver.quickReplyTranslations[msg.id]

                        // Carry the template's own formatting through unchanged — the text
                        // is unchanged, so the entity ranges are still valid. Custom-emoji
                        // entities are dropped: they reference sticker files that would have
                        // to be supplied via inlineStickers, and a dangling reference renders
                        // as a broken glyph.
                        var aiAttributes: [MessageAttribute] = []
                        if let aiEntities = msg.attributes.first(where: { $0 is TextEntitiesMessageAttribute }) as? TextEntitiesMessageAttribute {
                            let aiKeptEntities = aiEntities.entities.filter { aiEntity in
                                if case .CustomEmoji = aiEntity.type {
                                    return false
                                }
                                return true
                            }
                            if !aiKeptEntities.isEmpty {
                                aiAttributes.append(TextEntitiesMessageAttribute(entities: aiKeptEntities))
                            }
                        }
                        // Local-only: makes the sent bubble and the chat-list preview render
                        // in English. Never sent to Telegram's servers.
                        if !storedText.isEmpty, let aiEnglish = cachedEnglish, !aiEnglish.isEmpty {
                            aiAttributes.append(TranslationMessageAttribute(text: aiEnglish, entities: [], toLang: "en"))
                        }
                        let aiAttributesToSend = aiAttributes

                        AILogger.log("QR-SEND VERBATIM: msg=\\(msg.id.id) peer=\\(aiPeerId64) hasMedia=\\(mediaRef != nil) hasEnglish=\\(cachedEnglish != nil) len=\\(storedText.count)")

                        AIOutgoingMessageQueue.shared.enqueueReady(
                            text: storedText,
                            peerId: peerId,
                            sendAction: { [weak self] aiReadyText -> Bool in
                                guard let self = self else { return false }
                                let _ = enqueueMessages(account: self.context.account, peerId: peerId, messages: [
                                    .message(text: aiReadyText, attributes: aiAttributesToSend, inlineStickers: [:],
                                             mediaReference: mediaRef, threadId: threadId,
                                             replyToMessageId: nil, replyToStoryId: nil,
                                             localGroupingKey: nil, correlationId: nil,
                                             bubbleUpEmojiOrStickersets: [])
                                ]).start()
                                return true
                            },
                            restoreAction: { _ in
                                // Quick reply has no input box to restore — no-op.
                            },
                            errorAction: { [weak self] message in
                                guard let self = self else { return }
                                AILogger.log("POPUP SHOWN: quick reply — \\(message)")
                                self.present(UndoOverlayController(
                                    presentationData: self.presentationData,
                                    content: .info(title: nil, text: message, timeout: 5.0, customUndoText: nil),
                                    elevatedLayout: true,
                                    action: { _ in return false }
                                ), in: .current)
                            }
                        )
                    }
                })
            })"""

    content = content.replace(old_code, new_code, 1)

    with open(filepath, "w") as f:
        f.write(content)

    print(f"Patched {filepath}: quick reply templates are sent VERBATIM (no translation)")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_ChatControllerLoadDisplayNode.swift>")
        sys.exit(1)

    patch_quick_reply(sys.argv[1])
