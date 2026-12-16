import Foundation

enum ExportError: Error { case message(String) }

@main
struct CheckReplace {
    static func main() throws {
        let args = CommandLine.arguments
        guard args.count == 4 else { throw ExportError.message("source encoded output") }
        let src = URL(fileURLWithPath:args[1]), video = URL(fileURLWithPath:args[2])
        let product = URL(fileURLWithPath:args[3])
        let before = try MovieTimeline.retainedBytes(src)
        try MovieTimeline.replaceVideo(src,encoded:video,output:product)
        let after = try MovieTimeline.retainedBytes(product)
        guard before > 0, after > 0,
              try MovieTimeline.readChapters(src) == MovieTimeline.readChapters(product) else {
            throw ExportError.message("invalid retained data or chapter mismatch")
        }
        print("retained source=\(before) result=\(after)")
    }
}
