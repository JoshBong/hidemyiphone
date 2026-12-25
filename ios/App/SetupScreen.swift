import SwiftUI

struct SetupScreen: View {
    @Environment(Phone.self) private var phone
    @State private var importing = false

    var body: some View {
        VStack(alignment: .leading, spacing: 24) {
            Spacer()
            Text("One-time setup").font(.largeTitle.bold())
            Label("Plug this iPhone into your computer.", systemImage: "cable.connector")
            Label("Open hidemyiphone there and wait until it says you're set.", systemImage: "laptopcomputer")
            Label("Come back here. You won't need the computer to change your location.", systemImage: "iphone")
            Spacer()
            if let error = phone.error { Text(error).foregroundStyle(.red) }
            Button("I have a pairing file") { importing = true }
                .frame(maxWidth: .infinity)
        }
        .font(.title3)
        .padding(28)
        .fileImporter(isPresented: $importing, allowedContentTypes: [.data]) { result in
            if case .success(let url) = result { phone.importPairing(url) }
        }
    }
}
