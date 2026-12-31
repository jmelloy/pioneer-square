import SwiftUI

struct PullRequestView: View {
    let workspace: GuildWorkspace
    let taskID: String
    var fromAlert = false
    @State private var model = ReviewModel<PullRequest>()

    var body: some View {
        Group {
            if workspace.currentRun(taskID, fromAlert: fromAlert) == nil {
                ContentUnavailableView("Task unavailable", systemImage: "lock")
            } else if let pull = model.value {
                list(pull)
            } else {
                ReviewStatus(failure: model.failure) { Task { await load() } }
            }
        }
        .navigationTitle("Pull request")
        .toolbar {
            Button("Refresh", systemImage: "arrow.clockwise") { Task { await load() } }
                .disabled(model.loading)
        }
        // Reruns when returning from a file and after a reconnect, so the head stays current.
        .task(id: workspace.syncRevision) { await load() }
    }

    private func load() async {
        await model.load(workspace) { try await workspace.api.pullRequest(taskID) }
    }

    private func list(_ pull: PullRequest) -> some View {
        List {
            Section {
                Text(pull.title).font(.title3.bold())
                LabeledContent("Repository", value: "\(pull.repo) #\(String(pull.number))")
                LabeledContent("State", value: pull.state.capitalized)
                LabeledContent("Base", value: pull.base)
                LabeledContent("Head", value: "\(pull.head) · \(pull.headSha.prefix(7))")
                if let url = pull.link {
                    Link(destination: url) {
                        Label("Open in GitHub", systemImage: "arrow.up.right.square")
                    }
                }
            }
            Section("Checks") {
                ForEach(pull.checks.unavailable, id: \.self) { source in
                    Label("\(source.capitalized) unavailable", systemImage: "questionmark.circle")
                        .foregroundStyle(.secondary)
                }
                if pull.checks.items.isEmpty && pull.checks.unavailable.isEmpty {
                    Text("No checks reported for this commit").foregroundStyle(.secondary)
                }
                ForEach(Array(pull.checks.items.enumerated()), id: \.offset) { _, check in
                    if let url = check.link {
                        Link(destination: url) { row(check) }
                    } else {
                        row(check)
                    }
                }
                if pull.checks.truncated {
                    Text("Some checks are not shown. Open in GitHub to see all.").font(.caption)
                }
            }
            Section("Changed files (\(pull.changedFiles))") {
                if pull.files.isEmpty { Text("No changed files").foregroundStyle(.secondary) }
                ForEach(pull.files) { file in
                    NavigationLink {
                        PullRequestFileView(
                            workspace: workspace, taskID: taskID, fromAlert: fromAlert,
                            file: file, headSHA: pull.headSha,
                            url: pull.link?.appending(path: "files"))
                    } label: {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(file.path).font(.callout.monospaced())
                            if let previous = file.previousPath {
                                Text("from \(previous)").font(.caption).foregroundStyle(.secondary)
                            }
                            Text(
                                "\(file.status.capitalized) · +\(file.additions) −\(file.deletions)"
                            )
                            .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
                if pull.filesTruncated {
                    Text("Some files are not listed. Open in GitHub to see all.").font(.caption)
                }
            }
        }
        .refreshable { await load() }
    }

    private func row(_ check: PullRequest.Check) -> some View {
        let symbol =
            switch check.outcome {
            case .passed: "checkmark.circle.fill"
            case .failed: "xmark.circle.fill"
            case .waiting: "clock"
            }
        let tint: Color =
            switch check.outcome {
            case .passed: .green
            case .failed: .red
            case .waiting: .orange
            }
        return HStack {
            Image(systemName: symbol).foregroundStyle(tint).accessibilityHidden(true)
            Text(check.name)
            Spacer()
            Text(check.state.replacingOccurrences(of: "_", with: " ").capitalized)
                .font(.caption).foregroundStyle(.secondary)
        }
        .accessibilityElement(children: .combine)
    }
}

private struct ReviewStatus: View {
    let failure: String?
    let retry: () -> Void

    var body: some View {
        if let failure {
            ContentUnavailableView {
                Label("Can’t show this pull request", systemImage: "exclamationmark.triangle")
            } description: {
                Text(failure)
            } actions: {
                Button("Try again", action: retry)
            }
        } else {
            ProgressView("Loading from GitHub")
        }
    }
}

private struct PullRequestFileView: View {
    let workspace: GuildWorkspace
    let taskID: String
    let fromAlert: Bool
    let file: PullRequest.File
    let headSHA: String
    let url: URL?
    @State private var model = ReviewModel<PullRequestFile>()
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        Group {
            if workspace.currentRun(taskID, fromAlert: fromAlert) == nil {
                ContentUnavailableView("Task unavailable", systemImage: "lock")
            } else if let diff = model.value {
                list(diff)
            } else if model.headChanged, let failure = model.failure {
                ContentUnavailableView {
                    Label("Pull request updated", systemImage: "arrow.triangle.2.circlepath")
                } description: {
                    Text(failure)
                } actions: {
                    // The file list reloads at the new head when it reappears.
                    Button("Back to changed files") { dismiss() }
                }
            } else {
                ReviewStatus(failure: model.failure) { Task { await load() } }
            }
        }
        .navigationTitle((file.path as NSString).lastPathComponent)
        .toolbar {
            Button("Refresh", systemImage: "arrow.clockwise") { Task { await load() } }
                .disabled(model.loading)
        }
        .task(id: workspace.syncRevision) { await load() }
    }

    private func load() async {
        await model.load(workspace) {
            try await workspace.api.pullRequestFile(taskID, path: file.path, headSHA: headSHA)
        }
    }

    private func list(_ diff: PullRequestFile) -> some View {
        let lines = diff.patch?.components(separatedBy: "\n") ?? []
        return List {
            Section {
                Text(file.path).font(.callout.monospaced()).textSelection(.enabled)
                if let notice = diff.notice {
                    Label(notice, systemImage: "info.circle")
                }
                if let url {
                    Link(destination: url) {
                        Label("Open in GitHub", systemImage: "arrow.up.right.square")
                    }
                }
            }
            // Above the diff, so a long patch does not bury the discussion.
            Section("Review comments") {
                if diff.comments.isEmpty {
                    Text("No review comments on this file").foregroundStyle(.secondary)
                }
                ForEach(diff.comments) { comment in
                    VStack(alignment: .leading, spacing: 4) {
                        Text(
                            "\(comment.author ?? "Deleted user") · \(comment.location)"
                                + (comment.inReplyToId == nil ? "" : " · Reply")
                        )
                        .font(.caption).foregroundStyle(.secondary)
                        MarkdownText(content: comment.body)
                    }
                }
                if diff.commentsTruncated {
                    Text("Some comments are not shown. Open in GitHub to see all.").font(.caption)
                }
            }
            if !lines.isEmpty {
                Section("Diff") {
                    ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                        Text(line.isEmpty ? " " : line)
                            .font(.caption.monospaced())
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .listRowBackground(background(line))
                            .listRowSeparator(.hidden)
                    }
                }
            }
        }
        .refreshable { await load() }
    }

    private func background(_ line: String) -> Color {
        if line.hasPrefix("+") { return .green.opacity(0.15) }
        if line.hasPrefix("-") { return .red.opacity(0.15) }
        if line.hasPrefix("@@") { return .accentColor.opacity(0.12) }
        return .clear
    }
}
