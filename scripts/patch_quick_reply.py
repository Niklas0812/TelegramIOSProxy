#!/usr/bin/env python3
"""Patch ChatControllerLoadDisplayNode.swift to handle Quick Reply shortcuts.

Telegram Premium's Quick Reply feature calls `sendMessageShortcut()` which sends
via the server API directly (messages.sendQuickReplyMessages), bypassing all local
translation patches.

Quick reply templates are authored in GERMAN on the account, i.e. already in the
recipient's language. A German template is therefore sent **VERBATIM** — no
/translate call at all:

  - the recipient gets the template exactly as written, including its formatting;
  - the operator still reads English, because the English produced by
    `AIBackgroundTranslationObserver.translateQuickReplyTemplates()` is attached to
    the sent message as a `TranslationMessageAttribute`, so the local bubble (and
    the chat-list preview) render in English;
  - the "/" dropdown shows the same cached English.

BUT the accounts also carry templates that operators typed in ENGLISH (verified
2026-09-09 from the backend log: every account had 3-7 of them, e.g. "please split
the payment, first 15 € then 10 €…", "Do you have time now?", "Which handsign do
you want as fakecheck?"). Build 130/131 sent those verbatim too, so German
customers received English. Each template is now classified on the device with
`AITemplateLanguageDetector` (logged as `QR-LANG`):

  - german / undetermined (emoji, links, names, one-word greetings) -> VERBATIM
  - english                                                        -> EN->DE through
    `AIOutgoingMessageQueue.enqueue()` — the same pipeline as typed text (claim
    check, retries, strict failure = not sent), with the English attached locally.

The detector never translates a text that carries German function words, so a
German template is never touched; only unambiguous English is translated.

History: until build 129 this path fed the cached ENGLISH into the queue and
translated it back EN->DE on every send, which regenerated the German in the
outgoing prompt's lowercase style ("Freunde und Familie" came back as English
"friends and family"). Build 130 switched to verbatim for everything, which
exposed the English-authored templates. This version keeps verbatim for German
and restores the translation only for English.

Ordering: templates go through `AIOutgoingMessageQueue` (enqueueReady for
verbatim, enqueue for English), so a template cannot overtake an earlier typed
message that is still waiting on its translation.

Cache freshness: the English attached to a verbatim send is only used when it was
produced for the template's CURRENT text (`quickReplyEnglish(id:text:)`); a
template edited since the last scan triggers a re-scan instead of carrying a
stale English.

Claim guard: the pre-flight /claim call BLOCKS (verbatim sends make no /translate
call that could surface `user_claimed`). `applyClaimGuard()` returns .allowed for
bot chats and peer 777000, and .networkError (fail-open) when the backend is
unreachable.

Paths:
  - German/neutral text template (with or without media) -> verbatim enqueue + English attribute
  - English text template (with or without media)        -> EN->DE queue, English attribute
  - Media-only template (empty text)                     -> verbatim enqueue, no attribute
  - Translation off / bot chat / non-whitelisted chat / empty view
                                                         -> native sendMessageShortcut() (verbatim)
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
            // German templates are sent VERBATIM (no /translate call). Templates that were
            // typed in English on the account are translated EN->DE first, like typed text.
            // The operator reads English locally either way via TranslationMessageAttribute.
            let _ = (self.context.account.viewTracker.quickReplyMessagesViewForLocation(quickReplyId: shortcutId)
            |> take(1)
            |> deliverOnMainQueue).start(next: { [weak self] view, _, _ in
                guard let self = self else { return }

                let aiPeerId64 = peerId.id._internalGetInt64Value()
                AILogger.log("OUT-PATH [quick-reply]: peer=\\(aiPeerId64) entries=\\(view.entries.count)")

                // Claim guard — BLOCKING. Verbatim sends make no /translate call, so this
                // is the only place the claim can be enforced for them. applyClaimGuard()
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
                    // send the shortcut natively. That is verbatim too.
                    if !AITranslationSettings.enabled
                        || AIBackgroundTranslationObserver.botChatIds.contains(aiPeerId64)
                        || (!AITranslationSettings.enabledChatIds.isEmpty && !AITranslationSettings.enabledChatIds.contains(aiPeerId64))
                        || view.entries.isEmpty {
                        AILogger.log("QR-SEND NATIVE: peer=\\(aiPeerId64) shortcut=\\(shortcutId)")
                        self.context.engine.accountData.sendMessageShortcut(peerId: peerId, id: shortcutId)
                        return
                    }

                    let threadId = self.chatLocation.threadId
                    var aiNeedsRescan = false

                    for entry in view.entries {
                        let msg = entry.message
                        let storedText = msg.text
                        let mediaRef: AnyMediaReference? = msg.media.first.flatMap { AnyMediaReference.standalone(media: $0) }
                        // Only the English produced for THIS text is used — a template edited
                        // after the scan would otherwise get the stale English attached.
                        let cachedEnglish = AIBackgroundTranslationObserver.quickReplyEnglish(id: msg.id, text: storedText)
                        if !storedText.isEmpty && cachedEnglish == nil {
                            aiNeedsRescan = true
                        }

                        // The template's own formatting. Custom-emoji entities are dropped:
                        // they reference sticker files that would have to be supplied via
                        // inlineStickers, and a dangling reference renders as a broken glyph.
                        var aiKeptEntities: [MessageTextEntity] = []
                        if let aiEntities = msg.attributes.first(where: { $0 is TextEntitiesMessageAttribute }) as? TextEntitiesMessageAttribute {
                            aiKeptEntities = aiEntities.entities.filter { aiEntity in
                                if case .CustomEmoji = aiEntity.type {
                                    return false
                                }
                                return true
                            }
                        }

                        let aiVerdict = AITemplateLanguageDetector.classify(storedText)
                        if !storedText.isEmpty {
                            AILogger.log("QR-LANG: msg=\\(msg.id.id) \\(aiVerdict.summary) text='\\(String(storedText.prefix(40)))'")
                        }

                        if !storedText.isEmpty && aiVerdict.language == .english && AITranslationSettings.autoTranslateOutgoing {
                            // English-authored template: EN->DE through the normal outgoing
                            // pipeline so the customer reads German. Entities are dropped
                            // because their ranges index the English text.
                            AILogger.log("QR-SEND TRANSLATE: msg=\\(msg.id.id) peer=\\(aiPeerId64) hasMedia=\\(mediaRef != nil) len=\\(storedText.count) — template is English, translating EN->DE")
                            AIOutgoingMessageQueue.shared.enqueue(
                                text: storedText,
                                peerId: peerId,
                                context: self.context,
                                sendAction: { [weak self] aiTranslatedText -> Bool in
                                    guard let self = self else { return false }
                                    let aiTranslatedAttributes: [MessageAttribute] = [
                                        TranslationMessageAttribute(text: storedText, entities: [], toLang: "en")
                                    ]
                                    let _ = enqueueMessages(account: self.context.account, peerId: peerId, messages: [
                                        .message(text: aiTranslatedText, attributes: aiTranslatedAttributes, inlineStickers: [:],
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
                            continue
                        }

                        // German (or language-neutral) template: VERBATIM. The text is
                        // unchanged, so the entity ranges are still valid.
                        var aiAttributes: [MessageAttribute] = []
                        if !aiKeptEntities.isEmpty {
                            aiAttributes.append(TextEntitiesMessageAttribute(entities: aiKeptEntities))
                        }
                        // Local-only: makes the sent bubble and the chat-list preview render
                        // in English. Never sent to Telegram's servers.
                        if !storedText.isEmpty, let aiEnglish = cachedEnglish, !aiEnglish.isEmpty {
                            aiAttributes.append(TranslationMessageAttribute(text: aiEnglish, entities: [], toLang: "en"))
                        }
                        let aiAttributesToSend = aiAttributes

                        AILogger.log("QR-SEND VERBATIM: msg=\\(msg.id.id) peer=\\(aiPeerId64) lang=\\(aiVerdict.language.rawValue) hasMedia=\\(mediaRef != nil) hasEnglish=\\(cachedEnglish != nil) len=\\(storedText.count)")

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

                    if aiNeedsRescan {
                        // A template without valid cached English (never scanned, scan failed,
                        // or edited since): refresh the cache so the next send and the "/"
                        // list carry the English for it.
                        AILogger.log("QR-SEND: template without cached English — triggering re-scan")
                        AIBackgroundTranslationObserver.translateQuickReplyTemplates(context: self.context)
                    }
                })
            })"""

    content = content.replace(old_code, new_code, 1)

    with open(filepath, "w") as f:
        f.write(content)

    print(f"Patched {filepath}: quick reply templates — German verbatim, English translated EN->DE")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_ChatControllerLoadDisplayNode.swift>")
        sys.exit(1)

    patch_quick_reply(sys.argv[1])
