import SwiftUI

@main
struct HideMyiPhoneApp: App {
    @State private var phone = Phone()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            Group {
                if phone.paired { MapScreen() } else { SetupScreen() }
            }
            .environment(phone)
            .task(id: phase) { if phase == .active { await phone.watch() } }
        }
    }
}
