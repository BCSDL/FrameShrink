import BackgroundTasks
import UIKit

/// One foreground-initiated export at a time. The folder watcher never asks
/// iOS for a continued processing task on its own.
@MainActor
final class ContinuedExport {
    static let shared = ContinuedExport()
    private init() {}

    private(set) var mode = "idle"
    private var registration = "unregistered"
    private var identifier: String?
    private var generation: UUID?
    private var cancelWork: (() -> Void)?
    private var shortTask = UIBackgroundTaskIdentifier.invalid
    private var continuedTask: BGTask?
    private var progressAttempt = 0
    private var attemptStart: Int64 = 0
    private var displayedPercent = -1
    private var waiting: CheckedContinuation<String, Never>?
    private var timeout: Task<Void, Never>?

    func register() {
        // The scheduler terminates apps that register the same identifier twice.
        guard registration == "unregistered" else { return }
        registration = "unsupported"
        #if compiler(>=6.2) && !targetEnvironment(simulator)
        guard #available(iOS 26.0, *), let bundle = Bundle.main.bundleIdentifier else { return }
        let name = bundle + ".export"
        let info = Bundle.main.infoDictionary
        guard let permitted = info?["BGTaskSchedulerPermittedIdentifiers"] as? [String],
              permitted.contains(name) || permitted.contains(bundle + ".*"),
              (info?["UIBackgroundModes"] as? [String])?.contains("processing") == true else {
            // A personal signer may have changed only CFBundleIdentifier.
            registration = "identifierMismatch"
            return
        }
        let registered = BGTaskScheduler.shared.register(forTaskWithIdentifier: name, using: .main) { task in
            ContinuedExport.shared.accept(task)
        }
        registration = registered ? "registered" : "registrationDenied"
        if registered { identifier = name }
        #endif
    }

    func begin(cancel: @escaping () -> Void) async -> String {
        guard generation == nil else { return "busy" }
        let id = UUID()
        generation = id
        cancelWork = cancel
        // Cover the interval between submission and delivery. End this assertion
        // as soon as iOS grants the longer task, or retain it as a short fallback.
        shortTask = UIApplication.shared.beginBackgroundTask(withName: "帧度 · 完成视频导出") {
            guard self.generation == id, self.shortTask != .invalid else { return }
            self.expire("short")
        }
        #if compiler(>=6.2)
        if #available(iOS 26.0, *), let name = identifier,
           UIApplication.shared.applicationState == .active {
            let request = BGContinuedProcessingTaskRequest(
                identifier: name, title: "帧度 · 视频导出", subtitle: "准备视频"
            )
            request.strategy = .fail
            mode = "requesting"
            return await withCheckedContinuation { continuation in
                waiting = continuation
                do {
                    try BGTaskScheduler.shared.submit(request)
                } catch {
                    fallback("submission-\((error as NSError).code)")
                    return
                }
                guard waiting != nil else { return }
                // A successful submit is not proof of a running background task.
                timeout = Task { @MainActor in
                    do { try await Task.sleep(nanoseconds: 2_000_000_000) } catch { return }
                    guard self.generation == id, self.waiting != nil else { return }
                    BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: name)
                    self.fallback("launchTimeout")
                }
            }
        }
        #endif
        fallback(identifier == nil ? registration : "inactive")
        return mode
    }

    private func fallback(_ reason: String) {
        mode = (shortTask == .invalid ? "foreground:" : "short:") + reason
        resume()
    }

    private func resume() {
        timeout?.cancel()
        timeout = nil
        let continuation = waiting
        waiting = nil
        continuation?.resume(returning: mode)
    }

    #if compiler(>=6.2)
    @available(iOS 26.0, *)
    private func accept(_ delivered: BGTask) {
        guard waiting != nil, let id = generation, delivered.identifier == identifier,
              let task = delivered as? BGContinuedProcessingTask else {
            delivered.setTaskCompleted(success: false)
            return
        }
        continuedTask = task
        task.expirationHandler = { @Sendable in
            // iOS uses this same callback for a Live Activity cancellation.
            Task { @MainActor in
                guard self.generation == id, self.continuedTask != nil else { return }
                self.expire("continued")
            }
        }
        // Each retry uses the remaining units. Even two retries after 98.5%
        // must leave enough precision to report a long export continuously.
        progressAttempt = 0
        task.progress.totalUnitCount = 1_000_000_000
        task.progress.completedUnitCount = 0
        mode = "continued"
        endShortTask()
        resume()
    }
    #endif

    func update(_ progress: Double, attempt: Int = 1) {
        #if compiler(>=6.2)
        guard #available(iOS 26.0, *), let task = continuedTask as? BGContinuedProcessingTask,
              progress.isFinite, attempt > 0, attempt >= progressAttempt else { return }
        let previous = task.progress.completedUnitCount
        if attempt > progressAttempt {
            progressAttempt = attempt
            attemptStart = previous
            displayedPercent = -1
        }
        let total = task.progress.totalUnitCount
        let fraction = max(0, min(1, progress))
        // Reserve the last unit until the exported file passes verification.
        let units = min(total - 1, attemptStart + Int64(fraction * Double(total - attemptStart)))
        guard units > previous else { return }
        task.progress.completedUnitCount = units
        let percent = min(99, Int(fraction * 100))
        if percent != displayedPercent {
            displayedPercent = percent
            let label = attempt > 1 ? "第 \(attempt) 轮" : "正在导出"
            task.updateTitle(task.title, subtitle: "\(label) · \(percent)%")
        }
        #endif
    }

    private func expire(_ kind: String) {
        mode = "expired:" + kind
        cancelWork?()
        // Relinquish the OS assertion immediately, but keep this slot occupied
        // until the caller's cancelled export has unwound and called finish().
        completeTask(success: false)
    }

    private func endShortTask() {
        guard shortTask != .invalid else { return }
        let token = shortTask
        shortTask = .invalid
        UIApplication.shared.endBackgroundTask(token)
    }

    func finish(success: Bool) {
        guard generation != nil else { return }
        generation = nil
        completeTask(success: success)
    }

    private func completeTask(success: Bool) {
        cancelWork = nil
        if waiting != nil, let identifier {
            BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: identifier)
        }
        resume()
        if let task = continuedTask {
            continuedTask = nil
            task.expirationHandler = nil
            #if compiler(>=6.2)
            if #available(iOS 26.0, *), success, let job = task as? BGContinuedProcessingTask {
                job.progress.completedUnitCount = job.progress.totalUnitCount
            }
            #endif
            task.setTaskCompleted(success: success)
        }
        endShortTask()
    }
}
