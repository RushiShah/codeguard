export function ErrorBox({ error }: { error: Error | undefined }) {
  if (!error) return null;
  const detail = "detail" in error && typeof error.detail === "string" ? error.detail : error.message;
  return (
    <div role="alert" className="error-box">
      {detail || "Request failed"}
    </div>
  );
}
