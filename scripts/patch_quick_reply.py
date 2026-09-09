#!/usr/bin/env python3
"""Patch ChatControllerLoadDisplayNode.swift to handle Quick Reply shortcuts.

Telegram Premium's Quick Reply feature calls `sendMessageShortcut()` which sends
via the server API directly (messages.sendQuickReplyMessages), bypassing all local
translation patches.

Quick reply templates are authored in GERMAN on the account, i.e. already in the
recipient's language, and must reach the customer VERBATIM. The accounts also carry
templates that were typed in English, and those must be translated like a typed
message. The decision is NOT made on the device: every text template is sent to the
backend as ONE `kind=template` call (`AIOutgoingMessageQueue.enqueueTemplate` →
`/translate`). The backend asks the model once per distinct template text which
language it is written in, caches that verdict forever, and answers with the text
to put on the wire:

  - German template  -> the stored text itself (server-enforced verbatim, never
                        model output), the template's own formatting entities are
                        kept, the cached English preview is attached locally;
  - English template -> its German translation from the normal outgoing pipeline,
                        entities dropped (their ranges index the English text), the
                        stored English attached locally.

Either way the operator reads English in the sent bubble, the chat-list preview
and the "/" list via the local `TranslationMessageAttribute`.

History: until build 129 this path fed the cached ENGLISH into the queue and
translated it back EN->DE on every send, regenerating German templates in the
outgoing prompt's lowercase style. Build 130/131 sent everything verbatim, which
shipped the English-typed templates to customers in English. Builds 132 (never
deployed) used an on-device word-list heuristic; this version replaces it with the
backend verdict.

Ordering: templates go through `AIOutgoingMessageQueue` (enqueueTemplate for
text, enqueueReady for media-only), so a template cannot overtake an earlier
typed message that is still waiting on its translation. A backend failure means
the template is NOT sent and the standard popup is shown, exactly like typed text.

Cache freshness: the English attached to a verbatim send is only used when it was
produced for the template's CURRENT text (`quickReplyEnglish(id:text:)`); a
template edited since the last scan triggers a re-scan instead of carrying a
stale English.

Claim guard: the pre-flight /claim call BLOCKS; the backend call itself re-checks
the claim as well (same as typed text).

Paths:
  - Text template (with or without media) -> enqueueTemplate (backend verdict)
  - Media-only template (empty text)      -> enqueueReady (nothing to classify)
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
            // The backend decides per template (one cached model verdict per text):
            // German -> the stored text verbatim, English -> its German translation.
            // The operator reads English locally either way via TranslationMessageAttribute.
            let _ = (self.context.account.viewTracker.quickReplyMessagesViewForLocation(quickReplyId: shortcutId)
            |> take(1)
            |> deliverOnMainQueue).start(next: { [weak self] view, _, _ in
                guard let self = self else { return }

                let aiPeerId64 = peerId.id._internalGetInt64Value()
                AILogger.log("OUT-PATH [quick-reply]: peer=\\(aiPeerId64) entries=\\(view.entries.count)")

                // Claim guard — BLOCKING (the backend call re-checks it too, like typed
                // text). applyClaimGuard() returns .allowed for bot chats / peer 777000
                // and .networkError (fail-open) if the backend is unreachable.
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
                        let aiKeptEntitiesToSend = aiKeptEntities

                        // Runs once the queue has the final wire text from the backend.
                        // Same text as stored => German template sent verbatim: keep its
                        // formatting, show the cached English locally. Different text =>
                        // the template was English and was translated: entity ranges no
                        // longer apply, the stored English IS the local English.
                        let aiSendAction: (String) -> Bool = { [weak self] aiFinalText -> Bool in
                            guard let self = self else { return false }
                            let aiVerbatim = (aiFinalText == storedText)
                            var aiAttributes: [MessageAttribute] = []
                            if aiVerbatim && !aiKeptEntitiesToSend.isEmpty {
                                aiAttributes.append(TextEntitiesMessageAttribute(entities: aiKeptEntitiesToSend))
                            }
                            if !storedText.isEmpty {
                                // Local-only: makes the sent bubble and the chat-list preview
                                // render in English. Never sent to Telegram's servers.
                                let aiEnglish = aiVerbatim ? (cachedEnglish ?? "") : storedText
                                if !aiEnglish.isEmpty {
                                    aiAttributes.append(TranslationMessageAttribute(text: aiEnglish, entities: [], toLang: "en"))
                                }
                            }
                            AILogger.log("QR-SEND RESULT verbatim=\\(aiVerbatim) msg=\\(msg.id.id) peer=\\(aiPeerId64) hasMedia=\\(mediaRef != nil) len=\\(aiFinalText.count)")
                            let _ = enqueueMessages(account: self.context.account, peerId: peerId, messages: [
                                .message(text: aiFinalText, attributes: aiAttributes, inlineStickers: [:],
                                         mediaReference: mediaRef, threadId: threadId,
                                         replyToMessageId: nil, replyToStoryId: nil,
                                         localGroupingKey: nil, correlationId: nil,
                                         bubbleUpEmojiOrStickersets: [])
                            ]).start()
                            return true
                        }

                        let aiErrorAction: (String) -> Void = { [weak self] message in
                            guard let self = self else { return }
                            AILogger.log("POPUP SHOWN: quick reply — \\(message)")
                            self.present(UndoOverlayController(
                                presentationData: self.presentationData,
                                content: .info(title: nil, text: message, timeout: 5.0, customUndoText: nil),
                                elevatedLayout: true,
                                action: { _ in return false }
                            ), in: .current)
                        }

                        if storedText.isEmpty {
                            // Media-only template: nothing to classify or translate.
                            AILogger.log("QR-SEND MEDIA-ONLY: msg=\\(msg.id.id) peer=\\(aiPeerId64) hasMedia=\\(mediaRef != nil)")
                            AIOutgoingMessageQueue.shared.enqueueReady(
                                text: storedText,
                                peerId: peerId,
                                sendAction: aiSendAction,
                                restoreAction: { _ in
                                    // Quick reply has no input box to restore — no-op.
                                },
                                errorAction: aiErrorAction
                            )
                        } else {
                            AILogger.log("QR-SEND ASK-BACKEND: msg=\\(msg.id.id) peer=\\(aiPeerId64) hasMedia=\\(mediaRef != nil) hasEnglish=\\(cachedEnglish != nil) len=\\(storedText.count)")
                            AIOutgoingMessageQueue.shared.enqueueTemplate(
                                text: storedText,
                                peerId: peerId,
                                context: self.context,
                                sendAction: aiSendAction,
                                restoreAction: { _ in
                                    // Quick reply has no input box to restore — no-op.
                                },
                                errorAction: aiErrorAction
                            )
                        }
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

    print(f"Patched {filepath}: quick reply templates resolved by the backend (German verbatim, English translated)")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_ChatControllerLoadDisplayNode.swift>")
        sys.exit(1)

    patch_quick_reply(sys.argv[1])
