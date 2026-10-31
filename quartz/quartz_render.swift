// Render PDF pages to 8-bit gray PGM files (255 = white) with Quartz, without anti-aliasing unless "aa" is given.
// Used instead of poppler because poppler substitutes the regular face for non-embedded bold base fonts on macOS.
// usage: quartz_render in.pdf out-prefix dpi [aa] [--pages first-last] [--turn auto|cw|ccw]   -> out-prefix-001.pgm, ...
//        --turn: write the page turned by 90 degrees, as render.orient: ccw (auto: ccw if wider than tall) or cw
//        quartz_render --info in.pdf   -> one line per page: width height in points, as rendered (with /Rotate)
// (built by lbp6030/render.py)
import Foundation
import CoreGraphics

func die(_ s: String) -> Never {
    FileHandle.standardError.write((s + "\n").data(using: .utf8)!)
    exit(1)
}

func open(_ path: String) -> CGPDFDocument {
    guard let doc = CGPDFDocument(URL(fileURLWithPath: path) as CFURL) else { die("cannot open PDF") }
    if doc.isEncrypted && !doc.isUnlocked { die("PDF is encrypted") }
    return doc
}

func size(_ page: CGPDFPage) -> (Double, Double) {
    let box = page.getBoxRect(.cropBox)
    let w = Double(box.width), h = Double(box.height)
    return page.rotationAngle % 180 != 0 ? (h, w) : (w, h)
}

let args = CommandLine.arguments
if args.count == 3 && args[1] == "--info" {
    let doc = open(args[2])
    var out = ""
    for pn in stride(from: 1, through: doc.numberOfPages, by: 1) {
        guard let page = doc.page(at: pn) else { die("cannot read page \(pn)") }
        let (w, h) = size(page)
        out += "\(w) \(h)\n"
    }
    print(out, terminator: "")
    exit(0)
}
guard args.count >= 4 else { die("usage: quartz_render in.pdf out-prefix dpi [aa] [--pages first-last] [--turn auto|cw|ccw]") }
let prefix = args[2]
let dpi = Double(args[3]) ?? 600.0
let aa = args.dropFirst(4).contains("aa")
let doc = open(args[1])
var first = 1, last = max(1, doc.numberOfPages)
if let i = args.firstIndex(of: "--pages"), i + 1 < args.count {
    let r = args[i + 1].split(separator: "-").compactMap { Int($0) }
    guard r.count == 2, r[0] >= 1, r[0] <= r[1] else { die("bad --pages") }
    first = r[0]
    last = min(r[1], last)
}
var turn = "none"
if let i = args.firstIndex(of: "--turn"), i + 1 < args.count {
    turn = args[i + 1]
    guard ["auto", "cw", "ccw"].contains(turn) else { die("bad --turn") }
}

for pn in stride(from: first, through: last, by: 1) {
    guard let page = doc.page(at: pn) else { continue }
    let (wpt, hpt) = size(page)
    let w = Int((wpt / 72.0 * dpi).rounded())
    let h = Int((hpt / 72.0 * dpi).rounded())
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpaceCreateDeviceGray(),
                              bitmapInfo: CGImageAlphaInfo.none.rawValue) else { die("cannot create bitmap context") }
    ctx.setFillColor(gray: 1.0, alpha: 1.0)
    ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
    ctx.setAllowsAntialiasing(aa)
    ctx.setShouldAntialias(aa)
    ctx.setAllowsFontSmoothing(false)
    ctx.setShouldSmoothFonts(false)
    ctx.interpolationQuality = .high
    // scale to the requested dpi, then let Quartz map the crop box (with /Rotate) onto the page in points
    ctx.scaleBy(x: CGFloat(w) / CGFloat(wpt), y: CGFloat(h) / CGFloat(hpt))
    let t = page.getDrawingTransform(.cropBox, rect: CGRect(x: 0, y: 0, width: CGFloat(wpt), height: CGFloat(hpt)),
                                     rotate: 0, preserveAspectRatio: true)
    ctx.concatenate(t)
    ctx.drawPDFPage(page)
    guard let data = ctx.data else { die("no bitmap data") }
    let bpr = ctx.bytesPerRow
    let mode = turn == "auto" ? (w > h ? "ccw" : "none") : turn
    var out = Data()
    if mode == "none" {
        out = "P5\n\(w) \(h)\n255\n".data(using: .ascii)!
        for y in 0..<h {
            out.append(Data(bytes: data.advanced(by: y * bpr), count: w))
        }
    } else {                // row i of the turned page: column w - 1 - i top to bottom (ccw), column i bottom to top (cw)
        let src = data.assumingMemoryBound(to: UInt8.self)
        let (start, dx, dy) = mode == "ccw" ? (w - 1, -1, bpr) : ((h - 1) * bpr, 1, -bpr)   // turned (i, j) at
        var turned = [UInt8](repeating: 0, count: w * h)                                   // start + i dx + j dy
        turned.withUnsafeMutableBufferPointer { t in
            let tile = 64   // in tiles, for the cache
            for i0 in stride(from: 0, to: w, by: tile) {
                for j0 in stride(from: 0, to: h, by: tile) {
                    for i in i0..<min(i0 + tile, w) {
                        var s = start + i * dx + j0 * dy
                        for j in j0..<min(j0 + tile, h) {
                            t[i * h + j] = src[s]
                            s += dy
                        }
                    }
                }
            }
        }
        out = "P5\n\(h) \(w)\n255\n".data(using: .ascii)!
        out.append(contentsOf: turned)
    }
    let name = String(format: "%@-%03d.pgm", prefix, pn)
    do { try out.write(to: URL(fileURLWithPath: name)) } catch { die("cannot write \(name)") }
}
