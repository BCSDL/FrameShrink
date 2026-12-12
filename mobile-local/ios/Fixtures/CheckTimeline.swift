import Foundation
enum ExportError: Error { case message(String) }

@main
struct TestMovieClock {
    static func main() throws {
        let args = CommandLine.arguments
        guard args.count == 6, let rate = Double(args[3]), let id = Int32(args[4]) else { throw ExportError.message("arguments") }
        let input = URL(fileURLWithPath:args[1]), output = URL(fileURLWithPath:args[2])
        let audio = URL(fileURLWithPath:args[5])
        try MovieTimeline.rewrite(input, output:output, rate:rate, audio:[id:audio])
    }
}
