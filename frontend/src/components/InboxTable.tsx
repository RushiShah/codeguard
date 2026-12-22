"use client";

import Link from "next/link";
import { Badge } from "./Badge";
import type { InboxItem } from "@/lib/types";

function Status({ item }: { item: InboxItem }) {
  if (item.recommendation) return <Badge kind="recommendation" value={item.recommendation} />;
  if (item.revision_status) return <Badge kind="status" value={item.revision_status} />;
  return <span className="muted">Not reviewed yet</span>;
}

export function InboxTable({ items }: { items: InboxItem[] }) {
  return (
    <table className="inbox-table">
      <thead>
        <tr>
          <th>Project</th>
          <th>Pull request</th>
          <th>Author</th>
          <th>Recommendation</th>
          <th>Risk</th>
          <th>State</th>
        </tr>
      </thead>
      <tbody>
        {items.map((it) => {
          const label = `#${it.number} ${it.title}`;
          return (
            <tr key={it.pull_id}>
              <td>{it.project_name}</td>
              <td>
                <Link href={`/pulls/${it.pull_id}`} className="truncate" title={it.title}>
                  {label}
                </Link>
                {it.html_url.startsWith("https://github.com/") && (
                  <>
                    {" "}
                    <a href={it.html_url} target="_blank" rel="noopener noreferrer">
                      GitHub
                    </a>
                  </>
                )}
              </td>
              <td>{it.author}</td>
              <td>
                <Status item={it} />
              </td>
              <td>{it.risk_level ? <Badge kind="risk" value={it.risk_level} /> : null}</td>
              <td>
                {it.has_draft && <span className="marker">Draft saved</span>}
                {it.posted && <span className="marker">Posted</span>}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
