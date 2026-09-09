import Foundation
import NaturalLanguage

/// Language verdict for a quick-reply template.
///
/// Used by `patch_quick_reply.py` to decide whether a template can go out VERBATIM
/// (German or language-neutral) or has to run through the EN->DE outgoing pipeline
/// first (a template that was typed in English on the account).
///
/// The verdict is deliberately conservative in the German direction: a template that
/// contains German function words is never translated, a template without any usable
/// signal (emoji, links, names, one-word greetings) is sent verbatim too. Only a text
/// that reads as English beyond reasonable doubt is translated.
public enum AITemplateLanguage: String {
    case german
    case english
    case undetermined
}

public struct AITemplateLanguageVerdict {
    public let language: AITemplateLanguage
    public let germanHits: Int
    public let englishHits: Int
    public let wordCount: Int
    /// NLLanguageRecognizer's English probability; only computed for the borderline case.
    public let nlEnglish: Double

    public var summary: String {
        return "lang=\(language.rawValue) de=\(germanHits) en=\(englishHits) words=\(wordCount) nlEn=\(String(format: "%.2f", nlEnglish))"
    }
}

public enum AITemplateLanguageDetector {
    /// German function words and very common German chat words. Words that also exist in
    /// English chat (an, was, will, so, also, man, hat, war, die, in, am, kind, fast, still,
    /// ok, chat, cam, fake, check, baby, bby, darling, video, paypal, paysafe) are left out.
    private static let germanWords: Set<String> = [
        "ich", "du", "dich", "dir", "mir", "mich", "wir", "uns", "ihr", "euch", "sie", "er", "es",
        "und", "oder", "nicht", "nichts", "ist", "bist", "bin", "sind", "seid", "hast", "habe", "hab", "haben",
        "kann", "kannst", "können", "wenn", "dann", "denn", "noch", "schon", "auch", "nur", "mal", "ja", "nein",
        "bitte", "danke", "ein", "eine", "einen", "einem", "einer", "eines", "der", "das", "dem", "den", "des",
        "mit", "für", "auf", "aus", "bei", "nach", "von", "vom", "zu", "zum", "zur", "über", "unter", "ohne",
        "wie", "wo", "wer", "wem", "wen", "aber", "sehr", "mein", "meine", "meinen", "meinem", "meiner",
        "dein", "deine", "deinen", "deinem", "deiner", "kein", "keine", "keinen", "keinem", "keiner",
        "sich", "wird", "werden", "wurde", "hier", "jetzt", "heute", "morgen", "gerne", "gern", "lust", "doch",
        "schön", "machen", "mach", "mache", "gib", "geh", "sag", "sage", "willst", "wollen", "gibt", "muss",
        "musst", "soll", "sollst", "sollte", "darf", "darfst", "alles", "etwas", "immer", "nie", "wieder",
        "dass", "weil", "ob", "als", "ab", "bis", "seit", "gegen", "durch", "zwischen", "während",
        "dieser", "diese", "dieses", "diesem", "diesen", "welche", "welches", "welchen", "welcher",
        "sobald", "sonst", "leider", "einfach", "eigentlich", "bisschen", "bissl", "schatz", "süßer", "süße",
        "zahlen", "zahlung", "bezahlen", "bezahlt", "anruf", "anrufen", "bereit", "erst", "dabei", "damit",
        "zeig", "zeige", "schick", "schicke", "sende", "sendet", "gesendet", "natürlich", "vielleicht", "genau",
        "gefällt", "magst", "möchtest", "möchte", "hättest", "hätte", "wär", "wäre", "kurz", "kurzes", "kurzer",
        "geht", "gehts", "grad", "gerade", "schau", "guck", "kauf", "kaufen", "paket", "passt", "ruf", "rufst",
        "nehm", "nehme", "nimm", "brauch", "brauche", "mag", "freut", "freu", "liegt", "daran", "sowas",
        "trag", "zeigt", "schreib", "schreibe",
    ]

    /// English function words and unambiguous English chat words (see the exclusions above).
    private static let englishWords: Set<String> = [
        "i", "you", "your", "yours", "me", "my", "mine", "we", "our", "us", "they", "them", "their", "he", "she",
        "it", "its", "the", "a", "and", "or", "not", "is", "are", "were", "be", "been", "being", "have", "has",
        "had", "do", "does", "did", "done", "can", "could", "would", "should", "shall", "may", "might", "must",
        "if", "then", "than", "only", "just", "very", "really", "please", "thanks", "thank", "yes", "want",
        "wants", "like", "love", "need", "know", "let", "tell", "send", "get", "got", "give", "go", "going",
        "come", "here", "there", "now", "today", "when", "what", "where", "who", "why", "how", "which", "this",
        "that", "these", "those", "with", "for", "on", "at", "to", "of", "from", "by", "about", "into", "over",
        "after", "before", "but", "because", "as", "up", "out", "off", "down", "dont", "cant", "wont", "im",
        "ill", "ive", "youre", "thats", "whats", "hows", "lets", "isnt", "arent", "didnt", "doesnt", "wouldnt",
        "couldnt", "shouldnt", "some", "any", "all", "more", "most", "much", "many", "first", "next", "again",
        "too", "ready", "time", "pay", "day", "well", "went", "otherwise", "reject", "enable", "settings",
        "allow", "everyone", "anyone", "something", "else", "straight", "right", "place", "guarantee",
    ]

    private static let umlauts: Set<Character> = ["ä", "ö", "ü", "ß", "Ä", "Ö", "Ü"]

    /// Links, @handles and e-mail addresses carry no language and are removed first.
    private static let noiseRegex = try! NSRegularExpression(
        pattern: "(https?://\\S+|www\\.\\S+|\\S+\\.(?:de|com|me|net|org|io)(?:/\\S*)?|@\\w+|\\S+@\\S+\\.\\S+)",
        options: [.caseInsensitive]
    )
    private static let wordRegex = try! NSRegularExpression(pattern: "[A-Za-zÄÖÜäöüß']+", options: [])
    private static let englishClitics: Set<String> = ["s", "ll", "m", "re", "ve", "d", "t"]

    public static func classify(_ text: String) -> AITemplateLanguageVerdict {
        let nsText = text as NSString
        let stripped = noiseRegex.stringByReplacingMatches(
            in: text, options: [], range: NSRange(location: 0, length: nsText.length), withTemplate: " "
        )
        let normalized = stripped
            .replacingOccurrences(of: "\u{2019}", with: "'")
            .replacingOccurrences(of: "\u{2018}", with: "'")
        let nsNormalized = normalized as NSString

        var words: [String] = []
        for match in wordRegex.matches(in: normalized, options: [], range: NSRange(location: 0, length: nsNormalized.length)) {
            var word = nsNormalized.substring(with: match.range).lowercased()
            word = word.trimmingCharacters(in: CharacterSet(charactersIn: "'"))
            if let apostrophe = word.firstIndex(of: "'") {
                let head = String(word[word.startIndex..<apostrophe])
                let tail = String(word[word.index(after: apostrophe)...]).replacingOccurrences(of: "'", with: "")
                word = englishClitics.contains(tail) ? head : head + tail
            }
            if word.count >= 2 || word == "i" {
                words.append(word)
            }
        }

        var germanHits = 0
        var englishHits = 0
        for word in words {
            if germanWords.contains(word) {
                germanHits += 1
            } else if englishWords.contains(word) {
                englishHits += 1
            }
        }
        if text.contains(where: { umlauts.contains($0) }) {
            germanHits += 1
        }

        let wordCount = words.count
        var nlEnglish: Double = 0
        let language: AITemplateLanguage
        if germanHits >= 1 && englishHits <= 2 * germanHits {
            // Any real German signal that is not drowned out by English => verbatim.
            language = .german
        } else if (germanHits == 0 && englishHits >= 2) || (englishHits >= 4 && englishHits > 3 * germanHits) {
            language = .english
        } else if germanHits == 0 && englishHits == 1 && wordCount >= 3 {
            // Borderline: one English function word in a short text. Let the system
            // recognizer confirm before we translate anything.
            nlEnglish = englishProbability(of: normalized)
            language = nlEnglish >= 0.7 ? .english : .undetermined
        } else {
            language = .undetermined
        }

        return AITemplateLanguageVerdict(
            language: language,
            germanHits: germanHits,
            englishHits: englishHits,
            wordCount: wordCount,
            nlEnglish: nlEnglish
        )
    }

    private static func englishProbability(of text: String) -> Double {
        let recognizer = NLLanguageRecognizer()
        recognizer.languageConstraints = [.german, .english]
        recognizer.processString(text)
        let hypotheses = recognizer.languageHypotheses(withMaximum: 2)
        return hypotheses[.english] ?? 0.0
    }
}
