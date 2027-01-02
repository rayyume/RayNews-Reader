import SwiftUI

@MainActor @Observable final class AppState {
    private(set) var reader: ReaderSession?
    private(set) var record: BindingRecord?
    private(set) var connecting = false
    var message: String?
    var address = ""
    var login = ""
    private(set) var started = false

    func restore() {
        guard !started else { return }
        do {
            record = try BindingStore.load()
            started = true
            if let record, record.accountID != nil || UserDefaults.standard.string(forKey: "newsSite") == nil {
                address = record.site.url.absoluteString
                login = record.login
                guard let result = record.session else { return }
                if result.expiresAt <= Date().timeIntervalSince1970 {
                    message = "会话已过期，请重新登录。"
                    return
                }
                open(site: record.site, session: result)
            } else if let saved = UserDefaults.standard.string(forKey: "newsSite"),
                      let site = try? Site(saved) {
                address = site.url.absoluteString
                open(site: site)
            }
        } catch {
            message = error.localizedDescription
        }
    }

    func browse() {
        guard started, !connecting, record?.accountID == nil else { return }
        do {
            let site = try Site(address)
            UserDefaults.standard.set(site.url.absoluteString, forKey: "newsSite")
            open(site: site)
        } catch { message = error.localizedDescription }
    }

    func bind(password: String) async {
        guard started, !connecting else { return }
        connecting = true
        defer { connecting = false }
        message = nil
        do {
            let site = try Site(address)
            let username = login.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !username.isEmpty, !password.isEmpty else {
                throw ReaderError.message("请填写账号和密码。")
            }
            let api = RayAPI(site: site)
            defer { api.close() }
            try await api.checkBindingSupport()
            var pending: BindingRecord
            if let record, record.site == site && record.login == username {
                pending = record
            } else {
                guard record?.accountID == nil else { throw ReaderError.message("请先解除原有绑定。") }
                pending = try BindingRecord(site: site, login: username)
            }
            // Persist before sending so retries after a timeout or crash use the same proof.
            try BindingStore.save(pending)
            record = pending
            let result: LoginResult = try await api.call("auth/ios/bind", method: "POST", json: [
                "login": username, "password": password,
                "installation_secret": pending.installation, "operation_id": pending.operation
            ])
            if let previous = pending.accountID, previous != result.user.id {
                throw ReaderError.message("账号与现有绑定不一致。")
            }
            pending.login = result.user.email
            pending.boundAccount = result.user.id
            pending.session = result
            pending.operation = UUID().compact
            try BindingStore.save(pending)
            record = pending
            login = pending.login
            UserDefaults.standard.removeObject(forKey: "newsSite")
            open(site: site, session: result)
        } catch ReaderError.response(409, "binding_revoked", _) {
            clearLocal(message: "原绑定已撤销，请重新登录以创建新绑定。")
        } catch {
            message = error.localizedDescription
        }
    }

    private func open(site: Site, session: LoginResult? = nil) {
        let next = ReaderSession(site: site, login: session)
        next.api.unauthorized = { [weak self, weak next] revoked in
            guard let self, let next, self.reader === next else { return }
            if revoked {
                self.clearLocal(message: "网站已撤销这台设备的绑定。")
            } else {
                self.requireLogin()
            }
        }
        reader = next
        address = site.url.absoluteString
        message = nil
    }

    func requireLogin(explicit: Bool = false) {
        let guest = reader?.user == nil
        reader?.close()
        reader = nil
        UserDefaults.standard.removeObject(forKey: "newsSite")
        message = guest || explicit ? nil : "会话已过期，请重新登录。"
        if var record {
            login = record.login
            address = record.site.url.absoluteString
            if record.session != nil {
                record.boundAccount = record.accountID
                record.session = nil
                self.record = record
                do { try BindingStore.save(record) }
                catch { message = error.localizedDescription }
            }
        }
    }

    func unbind() async throws {
        guard let current = reader, let binding = current.binding else { return }
        let result: Confirmation = try await current.api.call("auth/ios/bindings/" + binding.id, method: "DELETE")
        if reader === current && result.ok { clearLocal() }
    }

    func clearLocal(message: String? = nil) {
        do {
            try BindingStore.remove()
            if let reader {
                reader.close()
                reader.library.erase()
            } else if let record, let account = record.accountID {
                ReadingLibrary(site: record.site, accountID: account).erase()
            }
            reader = nil
            record = nil
            login = ""
            UserDefaults.standard.removeObject(forKey: "newsSite")
            self.message = message
        } catch {
            reader?.close()
            reader = nil
            self.message = error.localizedDescription
        }
    }
}
