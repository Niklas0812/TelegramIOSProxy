import Foundation
import SwiftSignalKit
import TelegramCore

/// Implements Telegram's ExperimentalInternalTranslationService protocol
/// to hook our AI translation into the existing translation infrastructure.
/// This plugs into the built-in message translation pipeline with zero
/// modifications to the message rendering code.
public final class AIExperimentalTranslationService: ExperimentalInternalTranslationService {
    public init() {}

    public func translate(
        texts: [AnyHashable: String],
        fromLang: String,
        toLang: String
    ) -> Signal<[AnyHashable: String]?, NoError> {
        // Telegram's own pipeline (ChatHistoryListNode → translateMessageIds) re-queues every
        // visible message that has no matching TranslationMessageAttribute about once per
        // second. We never translate here — AIBackgroundTranslationObserver stores the
        // attribute itself — so answer with an immediate failure: `nil` makes
        // _internal_translateMessagesByPeerId return .fail(.generic), which
        // translateMessageIds() swallows, and nothing is stored.
        //
        // Returning `.single([:])` or the input texts was WRONG — Telegram then stored the
        // original text as its own "translation" (German shown as English). A never-
        // completing Signal (the previous approach) avoided that but leaked one subscriber
        // per batch for the lifetime of the process.
        return .single(nil)
    }
}

/// Call this during app initialization to register the AI translation service.
public func registerAITranslationService() {
    engineExperimentalInternalTranslationService = AIExperimentalTranslationService()
}

/// Call this when the global toggle changes to enable/disable the service.
public func updateAITranslationServiceRegistration() {
    if AITranslationSettings.enabled {
        engineExperimentalInternalTranslationService = AIExperimentalTranslationService()
    } else {
        engineExperimentalInternalTranslationService = nil
    }
}
