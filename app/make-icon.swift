// 生成 AppIcon.iconset：深色圆角底 + 绿色周额度环 + 琥珀色 5 小时环。
// 纯 CoreGraphics，无第三方依赖。用法：mkicon <out.iconset>

import AppKit
import CoreGraphics

func draw(size: CGFloat) -> Data? {
    let px = Int(size)
    guard let cs = CGColorSpace(name: CGColorSpace.sRGB),
          let ctx = CGContext(data: nil, width: px, height: px, bitsPerComponent: 8,
                              bytesPerRow: 0, space: cs,
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return nil }
    ctx.setAllowsAntialiasing(true)
    ctx.interpolationQuality = .high

    let s = size
    let inset = s * 0.055
    let rect = CGRect(x: inset, y: inset, width: s - inset * 2, height: s - inset * 2)
    let radius = s * 0.225

    // 背景：圆角矩形 + 竖向渐变
    let path = CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
    ctx.saveGState()
    ctx.addPath(path)
    ctx.clip()
    let colors = [
        CGColor(colorSpace: cs, components: [0.082, 0.106, 0.149, 1])!,
        CGColor(colorSpace: cs, components: [0.035, 0.043, 0.059, 1])!,
    ] as CFArray
    if let grad = CGGradient(colorsSpace: cs, colors: colors, locations: [0, 1]) {
        ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: s), end: CGPoint(x: 0, y: 0), options: [])
    }
    ctx.restoreGState()

    // 内描边
    ctx.addPath(CGPath(roundedRect: rect.insetBy(dx: s * 0.004, dy: s * 0.004),
                       cornerWidth: radius, cornerHeight: radius, transform: nil))
    ctx.setStrokeColor(CGColor(colorSpace: cs, components: [1, 1, 1, 0.07])!)
    ctx.setLineWidth(max(1, s * 0.006))
    ctx.strokePath()

    let center = CGPoint(x: s / 2, y: s / 2)

    func ring(radius r: CGFloat, width w: CGFloat, start: CGFloat, sweep: CGFloat,
              color: CGColor, track: CGColor) {
        ctx.setLineCap(.round)
        ctx.setLineWidth(w)
        // 轨道
        ctx.setStrokeColor(track)
        ctx.addArc(center: center, radius: r, startAngle: 0, endAngle: .pi * 2, clockwise: false)
        ctx.strokePath()
        // 进度
        ctx.setStrokeColor(color)
        ctx.addArc(center: center, radius: r, startAngle: start,
                   endAngle: start + sweep, clockwise: false)
        ctx.strokePath()
    }

    let white: CGFloat = 1
    let green = CGColor(colorSpace: cs, components: [0.239, 0.863, 0.592, white])!
    let amber = CGColor(colorSpace: cs, components: [0.941, 0.635, 0.294, white])!
    let greenTrack = CGColor(colorSpace: cs, components: [0.239, 0.863, 0.592, 0.14])!
    let amberTrack = CGColor(colorSpace: cs, components: [0.941, 0.635, 0.294, 0.12])!

    let outerR = s * 0.335
    let innerR = s * 0.215
    let outerW = s * 0.075
    let innerW = s * 0.055

    // 外环：每周剩余 84%（从 12 点顺时针）
    ring(radius: outerR, width: outerW, start: .pi / 2, sweep: -.pi * 2 * 0.84,
         color: green, track: greenTrack)
    // 内环：5 小时窗口只剩一点点（12%）
    ring(radius: innerR, width: innerW, start: .pi / 2, sweep: -.pi * 2 * 0.02,
         color: amber, track: amberTrack)

    // 中心点
    ctx.setFillColor(CGColor(colorSpace: cs, components: [0.902, 0.937, 1, 0.92])!)
    ctx.fillEllipse(in: CGRect(x: center.x - s * 0.028, y: center.y - s * 0.028,
                               width: s * 0.056, height: s * 0.056))

    guard let img = ctx.makeImage() else { return nil }
    let rep = NSBitmapImageRep(cgImage: img)
    rep.size = NSSize(width: s, height: s)
    return rep.representation(using: .png, properties: [:])
}

let out = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "AppIcon.iconset"
let fm = FileManager.default
try? fm.createDirectory(atPath: out, withIntermediateDirectories: true)

// iconset 需要 1x/2x 成对，直接用精确像素尺寸渲染
let pairs: [(String, CGFloat)] = [
    ("icon_16x16", 16), ("icon_16x16@2x", 32),
    ("icon_32x32", 32), ("icon_32x32@2x", 64),
    ("icon_128x128", 128), ("icon_128x128@2x", 256),
    ("icon_256x256", 256), ("icon_256x256@2x", 512),
    ("icon_512x512", 512), ("icon_512x512@2x", 1024),
]
for (name, size) in pairs {
    guard let data = draw(size: size) else {
        FileHandle.standardError.write("渲染失败：\(name)\n".data(using: .utf8)!)
        exit(1)
    }
    try data.write(to: URL(fileURLWithPath: "\(out)/\(name).png"))
}
print("iconset 已生成：\(out)")
