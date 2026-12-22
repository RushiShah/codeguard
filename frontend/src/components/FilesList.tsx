import type { ChangedFile } from "@/lib/types";

/** Changed files with +/- counts. Paths are repo content: rendered as text only. */
export function FilesList({ files }: { files: ChangedFile[] }) {
  if (files.length === 0) return <p className="muted">No changed files</p>;
  return (
    <table className="files-table">
      <thead>
        <tr>
          <th>File</th>
          <th>Status</th>
          <th>Added</th>
          <th>Removed</th>
        </tr>
      </thead>
      <tbody>
        {files.map((f) => (
          <tr key={f.path}>
            <td>
              <code className="truncate" title={f.path}>
                {f.path}
              </code>
              {f.previous_path && <span className="muted"> (from {f.previous_path})</span>}
            </td>
            <td>{f.status}</td>
            <td className="add">{`+${f.additions}`}</td>
            <td className="del">{`−${f.deletions}`}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
