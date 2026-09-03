import Foundation
import UIKit

/// Thread-safe in-memory ring buffer logger with backend upload.
///
/// The buffer (last 5000 entries) is mirrored to disk every few seconds and on
/// backgrounding, so the minutes before a crash survive the process. When the
/// next launch finds that the previous session ended while the app was in the
/// foreground (i.e. it did not go through didEnterBackground — a crash or a
/// watchdog kill), that mirrored buffer is uploaded automatically to the backend's
/// /logs endpoint, tagged "[previous session ...]". The manual "Send Logs" button
/// (`AILogger.sendToBackend`) keeps working exactly as before.
public final class AILogger {
    public static let shared = AILogger()

    private let lock = NSLock()
    private var entries: [(timestamp: String, message: String)] = []
    private let maxEntries = 5000
    /// Set whenever `entries` changed since the last flush to disk.
    private var dirty = false
    private let dateFormatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss.SSS"
        return f
    }()

    // MARK: - Persistence configuration

    private let persistQueue = DispatchQueue(label: "org.translategram.ailogger.persist", qos: .utility)
    private var persistTimer: DispatchSourceTimer?
    /// How often the buffer is mirrored to disk while it keeps changing.
    private static let persistInterval: TimeInterval = 10.0
    /// Only the newest entries are mirrored — enough context for a crash, cheap to write.
    private static let persistedEntryLimit = 2000
    private static let currentFileName = "ai_translation_log_current.json"
    private static let previousFileName = "ai_translation_log_previous.json"
    /// Exists while the app is in the foreground. Found at launch => the last session
    /// ended without going through didEnterBackground => crash / watchdog / jetsam.
    private static let foregroundMarkerName = "ai_translation_foreground.marker"

    private init() {
        // Log app lifecycle events + drive the disk mirror.
        NotificationCenter.default.addObserver(forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main) { [weak self] _ in
            AILogger.log("APP: didEnterBackground")
            self?.flushToDisk(synchronous: true)
            self?.setForegroundMarker(false)
        }
        NotificationCenter.default.addObserver(forName: UIApplication.willEnterForegroundNotification, object: nil, queue: .main) { [weak self] _ in
            AILogger.log("APP: willEnterForeground")
            self?.setForegroundMarker(true)
        }
        NotificationCenter.default.addObserver(forName: UIApplication.willTerminateNotification, object: nil, queue: .main) { [weak self] _ in
            AILogger.log("APP: willTerminate")
            self?.flushToDisk(synchronous: true)
            self?.setForegroundMarker(false)
        }

        self.cacheDeviceName()
        self.recoverPreviousSessionLog()
        self.setForegroundMarker(true)
        self.startPersistTimer()
    }

    // MARK: - Logging

    public static func log(_ message: String) {
        shared._log(message)
    }

    private func _log(_ message: String) {
        let ts = dateFormatter.string(from: Date())
        lock.lock()
        entries.append((timestamp: ts, message: message))
        if entries.count > maxEntries {
            entries.removeFirst(entries.count - maxEntries)
        }
        dirty = true
        lock.unlock()
        #if DEBUG
        print("[\(ts)] \(message)")
        #endif
    }

    // MARK: - Retrieve

    public static func getEntries() -> [(timestamp: String, message: String)] {
        shared.lock.lock()
        defer { shared.lock.unlock() }
        return shared.entries
    }

    public static func clear() {
        shared.lock.lock()
        shared.entries.removeAll()
        shared.dirty = true
        shared.lock.unlock()
    }

    // MARK: - Send to Backend (manual "Send Logs")

    /// POST all buffered log entries to the proxy server's /logs endpoint.
    /// Returns true on success via the completion handler.
    public static func sendToBackend(completion: @escaping (Bool) -> Void) {
        let entries = getEntries()
        if entries.isEmpty {
            completion(true)
            return
        }
        let payload: [[String: String]] = entries.map { ["ts": $0.timestamp, "msg": $0.message] }
        shared.upload(payload: payload, deviceSuffix: "") { ok in
            if ok {
                clear()
            }
            DispatchQueue.main.async { completion(ok) }
        }
    }

    // MARK: - Upload helper

    private func logsEndpointURL() -> URL? {
        let trimmed = AITranslationSettings.proxyServerURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            return nil
        }
        let url = trimmed.hasSuffix("/") ? "\(trimmed)logs" : "\(trimmed)/logs"
        return URL(string: url)
    }

    /// Read once on the main thread and cached: the uploader runs on `persistQueue`, and
    /// hopping to the main thread synchronously from there could deadlock against
    /// `flushToDisk(synchronous:)`, which makes the main thread wait for `persistQueue`.
    private var cachedDeviceName = "iPhone"

    private func cacheDeviceName() {
        let store: (String) -> Void = { [weak self] name in
            guard let self = self else { return }
            self.lock.lock()
            self.cachedDeviceName = name
            self.lock.unlock()
        }
        if Thread.isMainThread {
            store(UIDevice.current.name)
        } else {
            DispatchQueue.main.async {
                store(UIDevice.current.name)
            }
        }
    }

    private func deviceName() -> String {
        lock.lock()
        defer { lock.unlock() }
        return cachedDeviceName
    }

    /// Posts `payload` to /logs. `deviceSuffix` is appended to the device name so the
    /// backend log shows where the entries came from. Completion runs on an arbitrary thread.
    private func upload(payload: [[String: String]], deviceSuffix: String, completion: @escaping (Bool) -> Void) {
        guard let endpoint = self.logsEndpointURL() else {
            completion(false)
            return
        }
        let device = self.deviceName() + deviceSuffix
        let body: [String: Any] = [
            "entries": payload,
            "device": device,
            "sent_at": ISO8601DateFormatter().string(from: Date())
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else {
            completion(false)
            return
        }

        var request = URLRequest(url: endpoint)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = data
        request.timeoutInterval = 20

        URLSession.shared.dataTask(with: request) { _, response, error in
            if let error = error {
                AILogger.log("LOG-SEND failed: \(error.localizedDescription)")
                completion(false)
                return
            }
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            completion(status == 200)
        }.resume()
    }

    // MARK: - Disk mirror

    private static func logDirectoryURL() -> URL? {
        guard let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {
            return nil
        }
        let dir = base.appendingPathComponent("AITranslation", isDirectory: true)
        if !FileManager.default.fileExists(atPath: dir.path) {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: nil)
        }
        return dir
    }

    private func startPersistTimer() {
        let timer = DispatchSource.makeTimerSource(queue: persistQueue)
        timer.schedule(deadline: .now() + Self.persistInterval, repeating: Self.persistInterval, leeway: .seconds(2))
        timer.setEventHandler { [weak self] in
            self?.writeSnapshotToDisk()
        }
        timer.resume()
        persistTimer = timer
    }

    /// Mirrors the buffer to disk if it changed. `synchronous` waits for the write
    /// (used when the app is about to be suspended or terminated).
    private func flushToDisk(synchronous: Bool) {
        if synchronous {
            persistQueue.sync { self.writeSnapshotToDisk() }
        } else {
            persistQueue.async { self.writeSnapshotToDisk() }
        }
    }

    /// Must run on `persistQueue`.
    private func writeSnapshotToDisk() {
        lock.lock()
        let shouldWrite = dirty
        let snapshot = entries.suffix(Self.persistedEntryLimit)
        dirty = false
        lock.unlock()
        guard shouldWrite, let dir = Self.logDirectoryURL() else { return }

        let payload: [[String: String]] = snapshot.map { ["ts": $0.timestamp, "msg": $0.message] }
        guard let data = try? JSONSerialization.data(withJSONObject: payload) else { return }
        let url = dir.appendingPathComponent(Self.currentFileName)
        try? data.write(to: url, options: .atomic)
    }

    private func setForegroundMarker(_ present: Bool) {
        persistQueue.async {
            guard let dir = Self.logDirectoryURL() else { return }
            let url = dir.appendingPathComponent(Self.foregroundMarkerName)
            if present {
                try? Data().write(to: url)
            } else {
                try? FileManager.default.removeItem(at: url)
            }
        }
    }

    /// At launch: if the previous session ended in the foreground (marker still present),
    /// keep its mirrored buffer as "previous" and upload it. Otherwise discard it.
    private func recoverPreviousSessionLog() {
        persistQueue.async { [weak self] in
            guard let self = self, let dir = Self.logDirectoryURL() else { return }
            let fm = FileManager.default
            let current = dir.appendingPathComponent(Self.currentFileName)
            let previous = dir.appendingPathComponent(Self.previousFileName)
            let marker = dir.appendingPathComponent(Self.foregroundMarkerName)

            let endedInForeground = fm.fileExists(atPath: marker.path)
            if fm.fileExists(atPath: current.path) {
                if endedInForeground {
                    // Keep the newest crash context; an older unsent one is superseded.
                    if fm.fileExists(atPath: previous.path) {
                        try? fm.removeItem(at: previous)
                    }
                    try? fm.moveItem(at: current, to: previous)
                } else {
                    try? fm.removeItem(at: current)
                }
            }

            guard fm.fileExists(atPath: previous.path) else { return }
            guard let data = try? Data(contentsOf: previous),
                  let raw = try? JSONSerialization.jsonObject(with: data) as? [[String: String]],
                  !raw.isEmpty else {
                try? fm.removeItem(at: previous)
                return
            }

            AILogger.log("LOG-RECOVER: previous session ended in foreground (crash?) — uploading \(raw.count) recovered entries")
            var payload: [[String: String]] = [[
                "ts": "--:--:--.---",
                "msg": "LOG-RECOVER: entries below were mirrored to disk by the previous session, which ended while in the foreground (crash / watchdog / memory kill)"
            ]]
            payload.append(contentsOf: raw)

            // Give the network stack a moment after launch; retry on the next launch if it fails.
            self.persistQueue.asyncAfter(deadline: .now() + 8.0) { [weak self] in
                guard let self = self else { return }
                self.upload(payload: payload, deviceSuffix: " [previous session, ended in foreground]") { ok in
                    if ok {
                        try? FileManager.default.removeItem(at: previous)
                        AILogger.log("LOG-RECOVER: upload OK")
                    } else {
                        AILogger.log("LOG-RECOVER: upload failed — will retry on next launch")
                    }
                }
            }
        }
    }
}
