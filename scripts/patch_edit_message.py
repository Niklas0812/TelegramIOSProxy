#!/usr/bin/env python3
"""Patch ChatControllerLoadDisplayNode.swift so that EDITING a sent message is translated.

Editing goes through the `editMessage` closure and ends in
`pendingUpdateMessageManager.add(...)` — a path none of the send-side patches touch.
An operator who corrected an (already translated, German) message therefore replaced
it with raw English in the customer's chat (confirmed 2026-09-02 from a screenshot
showing the English bubble tagged "bearbeitet").

The edited English text now runs through AITranslationService.translateOutgoingStrict()
— the same pipeline as typed messages (claim check, retries). On success the message's
local TranslationMessageAttribute is updated to the NEW English first (so the operator's
own bubble keeps showing English; patch_edit_replay.py keeps it through the server echo),
then the German edit is submitted. On failure or a claim block the message is left
unchanged and the standard popup is shown. Text entities are dropped for translated
edits because their ranges refer to the English text.

NOT translated: edits of QUICK-REPLY TEMPLATES. The Business > Quick Replies editor
is a ChatController too, and editing a template there ends in the very same
`pendingUpdateMessageManager.add(...)` call (message namespace QuickReplyCloud, peer =
the account itself). Templates are authored in German and must be stored exactly as
typed — running them through the outgoing prompt rewrote them in its lowercase style
and turned an English draft into German behind the operator's back. Such edits are
now stored verbatim (logged as `EDIT SKIP`).
"""
import sys


MARKER = "// AI Translation: translate edited message"

OLD = ("                                strongSelf.context.account.pendingUpdateMessageManager.add("
       "messageId: editMessage.messageId, text: text.string, media: media, entities: entitiesAttribute, "
       "inlineStickers: inlineStickers, webpagePreviewAttribute: webpagePreviewAttribute, "
       "invertMediaAttribute: invertedMediaAttribute, disableUrlPreview: disableUrlPreview)\n")

NEW = '''                                // AI Translation: translate edited message
                                let aiEditMessageId = editMessage.messageId
                                let aiEditPeerId64 = aiEditMessageId.peerId.id._internalGetInt64Value()
                                let aiEditText = text.string
                                // Quick-reply templates (Business > Quick Replies editor) are
                                // stored exactly as typed — they are authored in German.
                                let aiEditIsTemplate = Namespaces.Message.allQuickReply.contains(aiEditMessageId.namespace)
                                if aiEditIsTemplate && !aiEditText.isEmpty && aiEditText != currentMessage.text {
                                    AILogger.log("EDIT SKIP: msg=\\(aiEditMessageId.id) is a quick-reply template — stored verbatim, not translated")
                                }
                                let aiEditNeedsTranslation = !aiEditText.isEmpty
                                    && aiEditText != currentMessage.text
                                    && !aiEditIsTemplate
                                    && AITranslationSettings.enabled
                                    && AITranslationSettings.autoTranslateOutgoing
                                    && aiEditPeerId64 != 777000
                                    && !AIBackgroundTranslationObserver.botChatIds.contains(aiEditPeerId64)
                                    && (AITranslationSettings.enabledChatIds.isEmpty || AITranslationSettings.enabledChatIds.contains(aiEditPeerId64))
                                if aiEditNeedsTranslation {
                                    AILogger.log("EDIT START: msg=\\(aiEditMessageId.id) peer=\\(aiEditPeerId64) text='\\(String(aiEditText.prefix(40)))'")
                                    let _ = (AITranslationService.shared.translateOutgoingStrict(text: aiEditText, chatId: aiEditMessageId.peerId, context: strongSelf.context)
                                    |> deliverOnMainQueue).startStandalone(next: { [weak strongSelf] aiOutcome in
                                        guard let strongSelf = strongSelf else { return }
                                        switch aiOutcome {
                                        case .success(let aiTranslated), .passthrough(let aiTranslated):
                                            AILogger.log("EDIT OK: msg=\\(aiEditMessageId.id) '\\(String(aiEditText.prefix(40)))' -> '\\(String(aiTranslated.prefix(40)))'")
                                            let aiEntities: TextEntitiesMessageAttribute? = (aiTranslated == aiEditText) ? entitiesAttribute : nil
                                            let _ = (strongSelf.context.account.postbox.transaction { transaction -> Void in
                                                transaction.updateMessage(aiEditMessageId, update: { aiCurrent in
                                                    var aiAttributes = aiCurrent.attributes.filter { !($0 is TranslationMessageAttribute) }
                                                    aiAttributes.append(TranslationMessageAttribute(text: aiEditText, entities: [], toLang: "en"))
                                                    return .update(StoreMessage(id: aiCurrent.id, globallyUniqueId: aiCurrent.globallyUniqueId, groupingKey: aiCurrent.groupingKey, threadId: aiCurrent.threadId, timestamp: aiCurrent.timestamp, flags: StoreMessageFlags(aiCurrent.flags), tags: aiCurrent.tags, globalTags: aiCurrent.globalTags, localTags: aiCurrent.localTags, forwardInfo: aiCurrent.forwardInfo.flatMap(StoreMessageForwardInfo.init), authorId: aiCurrent.author?.id, text: aiCurrent.text, attributes: aiAttributes, media: aiCurrent.media))
                                                })
                                            }
                                            |> deliverOnMainQueue).startStandalone(completed: { [weak strongSelf] in
                                                guard let strongSelf = strongSelf else { return }
                                                strongSelf.context.account.pendingUpdateMessageManager.add(messageId: aiEditMessageId, text: aiTranslated, media: media, entities: aiEntities, inlineStickers: inlineStickers, webpagePreviewAttribute: webpagePreviewAttribute, invertMediaAttribute: invertedMediaAttribute, disableUrlPreview: disableUrlPreview)
                                            })
                                        case .userClaimed:
                                            AILogger.log("POPUP SHOWN: edit blocked — user claimed msg=\\(aiEditMessageId.id) peer=\\(aiEditPeerId64)")
                                            strongSelf.present(UndoOverlayController(
                                                presentationData: strongSelf.presentationData,
                                                content: .info(title: nil, text: "This user was already claimed by someone else!", timeout: 5.0, customUndoText: nil),
                                                elevatedLayout: true,
                                                action: { _ in return false }
                                            ), in: .current)
                                        case .translationFailed:
                                            AILogger.log("POPUP SHOWN: edit translation failed msg=\\(aiEditMessageId.id) peer=\\(aiEditPeerId64)")
                                            strongSelf.present(UndoOverlayController(
                                                presentationData: strongSelf.presentationData,
                                                content: .info(title: nil, text: "Translation failed. Message not edited. Try again.", timeout: 5.0, customUndoText: nil),
                                                elevatedLayout: true,
                                                action: { _ in return false }
                                            ), in: .current)
                                        }
                                    })
                                } else {
                                    strongSelf.context.account.pendingUpdateMessageManager.add(messageId: editMessage.messageId, text: text.string, media: media, entities: entitiesAttribute, inlineStickers: inlineStickers, webpagePreviewAttribute: webpagePreviewAttribute, invertMediaAttribute: invertedMediaAttribute, disableUrlPreview: disableUrlPreview)
                                }
'''


def patch_edit_message(filepath: str) -> None:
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
        print(f"FATAL: expected exactly one pendingUpdateMessageManager.add(...) edit call, found {count}")
        print("Edited messages will NOT be translated.")
        sys.exit(1)

    content = content.replace(OLD, NEW, 1)

    with open(filepath, "w") as f:
        f.write(content)

    print(f"Patched {filepath}: edited messages are translated before pendingUpdateMessageManager.add")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path_to_ChatControllerLoadDisplayNode.swift>")
        sys.exit(1)

    patch_edit_message(sys.argv[1])
