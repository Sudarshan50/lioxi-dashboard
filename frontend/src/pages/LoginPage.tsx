import { FormEvent, useState } from "react";
import { useNavigate } from "react-router-dom";

import Button from "@/components/ui/Button";
import Card from "@/components/ui/Card";
import Input from "@/components/ui/Input";
import { useAuth } from "@/context/AuthContext";

export default function LoginPage() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setIsLoading(true);
    try {
      await login(username, password);
      navigate("/");
    } catch {
      setError("Invalid username or password");
    } finally {
      setIsLoading(false);
    }
  }

  return (
    <div className="app-aurora relative flex min-h-screen items-center justify-center overflow-hidden bg-surface px-4">
      <div className="pointer-events-none absolute left-1/2 top-1/3 h-72 w-72 -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent/20 blur-3xl" />
      <Card className="relative w-full max-w-md animate-fade-up border-white/10 px-6 py-8 shadow-glow sm:px-8">
        <div className="mb-8 text-center">
          <img src="/sb-ai-icon.svg" alt="" className="mx-auto mb-5 h-16 w-16 rounded-2xl shadow-glow" />
          <p className="text-[11px] font-semibold uppercase tracking-[0.22em] text-teal-200/80">Command center</p>
          <h1 className="gradient-title mt-2 text-3xl font-semibold tracking-tight">SB-AI</h1>
          <p className="mt-2 text-sm text-gray-400">Sign in to the live portal</p>
        </div>
        <form onSubmit={handleSubmit} className="flex flex-col gap-4">
          <Input label="Username" value={username} onChange={(e) => setUsername(e.target.value)} autoFocus required />
          <Input label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required />
          {error && <p className="break-words text-xs text-red-400">{error}</p>}
          <Button type="submit" isLoading={isLoading} className="mt-2 w-full py-2.5">
            Sign in
          </Button>
        </form>
      </Card>
    </div>
  );
}
