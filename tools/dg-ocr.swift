// dg-ocr: Apple Vision OCR on a PNG file, one line per recognized text block.
// usage: dg-ocr <image.png>
import Foundation
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count >= 2 else {
    FileHandle.standardError.write("usage: dg-ocr <image>\n".data(using: .utf8)!)
    exit(2)
}
guard let img = NSImage(contentsOfFile: args[1]),
      let tiff = img.tiffRepresentation,
      let bmp = NSBitmapImageRep(data: tiff),
      let cg = bmp.cgImage else {
    FileHandle.standardError.write("cannot load image: \(args[1])\n".data(using: .utf8)!)
    exit(1)
}
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.usesLanguageCorrection = true
try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
for obs in (req.results as? [VNRecognizedTextObservation]) ?? [] {
    if let top = obs.topCandidates(1).first {
        print(top.string)
    }
}
