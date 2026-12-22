import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // Serve images as-is: the image optimizer route would bypass the middleware Host check.
  images: { unoptimized: true },
  // Middleware sees a buffered copy of the request body (10 MB by default, the rest is
  // cut). Keep it above the backend's 200 MB ZIP limit plus multipart overhead so a
  // large upload reaches the proxy route intact.
  experimental: { middlewareClientMaxBodySize: "210mb" },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
          { key: "Referrer-Policy", value: "no-referrer" },
        ],
      },
    ];
  },
};

export default nextConfig;
