import Cocoa
import Foundation

guard CommandLine.arguments.count >= 2 else {
    fputs("usage: swift GenerateIcon.swift <iconset_dir>\n", stderr)
    exit(2)
}

let outDir = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)

let specs: [(String, CGFloat)] = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]

func renderIcon(size: CGFloat) -> Data? {
    let px = Int(size)
    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: px,
        pixelsHigh: px,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ) else { return nil }
    rep.size = NSSize(width: size, height: size)

    NSGraphicsContext.saveGraphicsState()
    guard let ctx = NSGraphicsContext(bitmapImageRep: rep) else { return nil }
    NSGraphicsContext.current = ctx
    let cg = ctx.cgContext

    let margin = size * 0.06
    let rect = CGRect(x: margin, y: margin, width: size - margin * 2, height: size - margin * 2)
    let radius = size * 0.22
    let squircle = NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius)

    // Deep navy-to-indigo background gradient
    let c1 = NSColor(calibratedRed: 0.059, green: 0.090, blue: 0.165, alpha: 1.0) // #0F172A
    let c2 = NSColor(calibratedRed: 0.118, green: 0.227, blue: 0.541, alpha: 1.0) // #1E3A8A
    if let grad = NSGradient(starting: c1, ending: c2) {
        grad.draw(in: squircle, angle: 65)
    }

    // Subtle cyan inner border
    NSColor(calibratedRed: 0.22, green: 0.74, blue: 0.97, alpha: 0.45).setStroke()
    squircle.lineWidth = max(1.0, size * 0.018)
    squircle.stroke()

    // Hub/node vector glyph (3 peripheral nodes connected to central gateway node)
    let cx = size * 0.5
    let cy = size * 0.58
    let ring = size * 0.21
    let nodes = [
        CGPoint(x: cx - ring, y: cy + ring * 0.52),
        CGPoint(x: cx + ring, y: cy + ring * 0.52),
        CGPoint(x: cx, y: cy - ring * 0.92),
    ]
    let center = CGPoint(x: cx, y: cy)

    cg.setStrokeColor(NSColor(calibratedRed: 0.38, green: 0.85, blue: 1.0, alpha: 0.85).cgColor)
    cg.setLineWidth(max(1.2, size * 0.036))
    cg.setLineCap(.round)
    for pt in nodes {
        cg.move(to: center)
        cg.addLine(to: pt)
        cg.strokePath()
    }

    let outerR = max(1.5, size * 0.055)
    cg.setFillColor(NSColor(calibratedRed: 0.56, green: 0.93, blue: 1.0, alpha: 1.0).cgColor)
    for pt in nodes {
        cg.fillEllipse(in: CGRect(x: pt.x - outerR, y: pt.y - outerR, width: outerR * 2, height: outerR * 2))
    }

    let hubR = max(2.2, size * 0.088)
    cg.setFillColor(NSColor(calibratedRed: 0.20, green: 0.83, blue: 0.60, alpha: 1.0).cgColor)
    cg.fillEllipse(in: CGRect(x: center.x - hubR, y: center.y - hubR, width: hubR * 2, height: hubR * 2))

    // Clean "DG" badge on larger icon sizes
    if size >= 64 {
        let font = NSFont.systemFont(ofSize: size * 0.16, weight: .bold)
        let attrs: [NSAttributedString.Key: Any] = [
            .font: font,
            .foregroundColor: NSColor(calibratedWhite: 0.96, alpha: 0.95),
        ]
        let str = NSAttributedString(string: "DG", attributes: attrs)
        let sz = str.size()
        str.draw(at: NSPoint(x: (size - sz.width) * 0.5, y: size * 0.14))
    }

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])
}

for (filename, size) in specs {
    guard let png = renderIcon(size: size) else {
        fputs("failed rendering \(filename)\n", stderr)
        exit(1)
    }
    try png.write(to: outDir.appendingPathComponent(filename))
}
