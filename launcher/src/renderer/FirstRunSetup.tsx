import {
  IconArrowRight,
  IconCheck,
  IconClipboard,
  IconExternalLink,
  IconFolder,
  IconKey,
  IconPlayerPlay,
  IconServer,
} from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";
import iconUrl from "../../../assets/icons/icon.png";
import type {
  BootstrapCredentials,
  EnvironmentConfig,
  EnvironmentKey,
  LauncherState,
  SetupLibrary,
  SetupLibraryInput,
} from "../shared";

const steps = [
  { label: "Set up the server", icon: IconServer },
  { label: "Set up administrator access", icon: IconKey },
  { label: "Add your first library", icon: IconFolder },
];

interface FirstRunSetupProps {
  draft: EnvironmentConfig;
  state: LauncherState;
  credentials: BootstrapCredentials | null;
  busy: boolean;
  error: string | null;
  notice: string | null;
  onField: (key: EnvironmentKey, value: string) => void;
  onBrowse: () => void;
  onStart: () => void;
  onOpenLogs: () => void;
  onFinish: () => void;
  run: (action: () => Promise<unknown>, success?: string) => Promise<void>;
}

/** Guide a new Windows profile through server settings, administrator access, and its first library. */
export function FirstRunSetup({
  draft,
  state,
  credentials,
  busy,
  error,
  notice,
  onField,
  onBrowse,
  onStart,
  onOpenLogs,
  onFinish,
  run,
}: FirstRunSetupProps) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [signedIn, setSignedIn] = useState(false);
  const [administrator, setAdministrator] = useState({
    username: "",
    password: "",
  });
  const [library, setLibrary] = useState<SetupLibrary | null>(null);
  const [libraryDraft, setLibraryDraft] = useState<SetupLibraryInput>({
    name: "",
    type: "movies",
    directory: "",
  });
  const ready = state.status === "running";
  const launching = ["starting", "stopping", "restarting"].includes(
    state.status,
  );
  const step = ready ? (signedIn ? 2 : 1) : 0;

  /** Authenticate with generated credentials or the user's existing administrator sign-in. */
  function signIn() {
    run(
      async () => {
        const existing = await window.zenstreamLauncher.signInForSetup(
          credentials ? undefined : administrator,
        );
        setAdministrator({ username: "", password: "" });
        setLibrary(existing);
        setSignedIn(true);
      },
      credentials
        ? "Sign-in details copied. Save them somewhere safe."
        : undefined,
    );
  }

  useEffect(() => {
    if (step !== 0) heading.current?.focus();
  }, [step]);

  return (
    <main className="setup-shell">
      <header className="setup-header brand-block">
        <img src={iconUrl} className="brand-icon" alt="" />
        <span>ZenStream Orchestrator</span>
      </header>

      <div className="setup-layout">
        <div className="setup-intro">
          <h1>Set up your media server</h1>
          <p>Make the media on this Windows PC available in ZenStream.</p>
          <ol className="setup-steps" aria-label="Setup progress">
            {steps.map(({ label, icon: Icon }, index) => (
              <li
                key={label}
                aria-current={index === step ? "step" : undefined}
                className={index < step ? "done" : undefined}
              >
                <span className="setup-step-icon">
                  {index < step ? <IconCheck size={19} /> : <Icon size={19} />}
                </span>
                {label}
              </li>
            ))}
          </ol>
        </div>

        <section className="setup-card" aria-labelledby="setup-heading">
          {error && (
            <p className="setup-feedback inline-error" role="alert">
              {error}
            </p>
          )}
          {notice && (
            <p className="setup-feedback" role="status">
              {notice}
            </p>
          )}

          {!ready ? (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                onStart();
              }}
            >
              <h2 id="setup-heading">Server settings</h2>
              <p>
                Choose a folder for Orchestrator’s database, artwork, and logs.
              </p>
              <fieldset disabled={busy || launching}>
                <label htmlFor="setup-data-folder">Data folder</label>
                <div className="input-with-action">
                  <input
                    id="setup-data-folder"
                    value={draft.METADATA_PATH}
                    onChange={(event) =>
                      onField("METADATA_PATH", event.target.value)
                    }
                    required
                  />
                  <button
                    className="button secondary"
                    type="button"
                    onClick={onBrowse}
                  >
                    <IconFolder size={17} /> Browse
                  </button>
                </div>

                <details className="setup-network">
                  <summary>Connection settings</summary>
                  <p>
                    Choose whether Orchestrator listens on this PC only or on
                    your network as well.
                  </p>
                  <div className="setup-network-fields">
                    <div>
                      <label htmlFor="setup-host">Server access</label>
                      <div className="input-with-action">
                        <select
                          id="setup-host"
                          value={draft.ORCHESTRATOR_HOST}
                          onChange={(event) =>
                            onField("ORCHESTRATOR_HOST", event.target.value)
                          }
                        >
                          <option value="127.0.0.1">This PC only</option>
                          <option value="0.0.0.0">
                            This PC and the network
                          </option>
                        </select>
                      </div>
                    </div>
                    <div>
                      <label htmlFor="setup-port">Port</label>
                      <div className="input-with-action">
                        <input
                          id="setup-port"
                          inputMode="numeric"
                          value={draft.ORCHESTRATOR_PORT}
                          onChange={(event) =>
                            onField("ORCHESTRATOR_PORT", event.target.value)
                          }
                        />
                      </div>
                    </div>
                  </div>
                </details>
              </fieldset>

              {(launching || state.error) && (
                <p className="setup-feedback" role="status">
                  {state.error ?? "Starting Orchestrator…"}
                </p>
              )}
              <div className="setup-actions">
                <button
                  className="button primary"
                  type="submit"
                  disabled={busy || launching}
                >
                  <IconPlayerPlay size={17} /> Save and start Orchestrator
                </button>
                {(launching || state.error) && (
                  <button
                    className="button secondary"
                    type="button"
                    disabled={busy}
                    onClick={onOpenLogs}
                  >
                    Open logs folder
                  </button>
                )}
              </div>
            </form>
          ) : !signedIn ? (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                signIn();
              }}
            >
              <h2 id="setup-heading" ref={heading} tabIndex={-1}>
                {credentials
                  ? "Save your administrator sign-in"
                  : "Sign in as administrator"}
              </h2>
              <p>
                {credentials
                  ? "Orchestrator generated these details. Copy them into your password manager so you can sign in to the dashboard later."
                  : "Enter the administrator credentials for this data folder."}
              </p>
              <fieldset className="setup-signin" disabled={busy}>
                <div>
                  <label htmlFor="setup-username">Username</label>
                  <div className="input-with-action">
                    <input
                      autoComplete="username"
                      required
                      readOnly={Boolean(credentials)}
                      id="setup-username"
                      value={credentials?.username ?? administrator.username}
                      onChange={(event) =>
                        setAdministrator({
                          ...administrator,
                          username: event.target.value,
                        })
                      }
                    />
                  </div>
                </div>
                <div>
                  <label htmlFor="setup-password">Password</label>
                  <div className="input-with-action">
                    <input
                      autoComplete="current-password"
                      required
                      readOnly={Boolean(credentials)}
                      id="setup-password"
                      type="password"
                      value={credentials?.password ?? administrator.password}
                      onChange={(event) =>
                        setAdministrator({
                          ...administrator,
                          password: event.target.value,
                        })
                      }
                    />
                  </div>
                </div>
              </fieldset>
              <div className="setup-actions">
                <button
                  className="button primary"
                  type="submit"
                  disabled={busy}
                >
                  {credentials ? (
                    <IconClipboard size={17} />
                  ) : (
                    <IconKey size={17} />
                  )}
                  {credentials
                    ? "Copy credentials and continue"
                    : "Sign in and continue"}
                </button>
              </div>
            </form>
          ) : library ? (
            <div>
              <h2 id="setup-heading" ref={heading} tabIndex={-1}>
                Your library is connected
              </h2>
              <p>
                Orchestrator is ready to scan <strong>{library.name}</strong>{" "}
                for media.
              </p>
              <p className="setup-address">{library.directory}</p>
              <div className="setup-actions">
                <button
                  className="button primary"
                  type="button"
                  disabled={busy}
                  onClick={onFinish}
                >
                  <IconExternalLink size={17} /> Finish and open dashboard{" "}
                  <IconArrowRight size={16} aria-hidden="true" />
                </button>
              </div>
            </div>
          ) : (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                run(async () => {
                  setLibrary(
                    await window.zenstreamLauncher.addSetupLibrary(
                      libraryDraft,
                    ),
                  );
                }, "Library added. Orchestrator queued an initial scan.");
              }}
            >
              <h2 id="setup-heading" ref={heading} tabIndex={-1}>
                Add your first media library
              </h2>
              <p>
                Choose a folder that already contains movies, TV shows or music.
                Orchestrator will scan it and make the media available to your
                ZenStream clients.
              </p>
              <fieldset className="setup-library-fields" disabled={busy}>
                <div className="setup-library-pair">
                  <div>
                    <label htmlFor="setup-library-name">Library name</label>
                    <div className="input-with-action">
                      <input
                        id="setup-library-name"
                        placeholder="My movies"
                        required
                        value={libraryDraft.name}
                        onChange={(event) =>
                          setLibraryDraft({
                            ...libraryDraft,
                            name: event.target.value,
                          })
                        }
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="setup-library-type">Media type</label>
                    <div className="input-with-action">
                      <select
                        id="setup-library-type"
                        value={libraryDraft.type}
                        onChange={(event) =>
                          setLibraryDraft({
                            ...libraryDraft,
                            type: event.target
                              .value as SetupLibraryInput["type"],
                          })
                        }
                      >
                        <option value="movies">Movies</option>
                        <option value="tv_series">TV shows</option>
                        <option value="music">Music</option>
                      </select>
                    </div>
                  </div>
                </div>
                <div>
                  <label htmlFor="setup-library-directory">Media folder</label>
                  <div className="input-with-action">
                    <input
                      id="setup-library-directory"
                      required
                      value={libraryDraft.directory}
                      onChange={(event) =>
                        setLibraryDraft({
                          ...libraryDraft,
                          directory: event.target.value,
                        })
                      }
                    />
                    <button
                      className="button secondary"
                      type="button"
                      onClick={() =>
                        run(async () => {
                          const directory =
                            await window.zenstreamLauncher.chooseSetupLibraryFolder();
                          if (directory)
                            setLibraryDraft((current) => ({
                              ...current,
                              directory,
                            }));
                        })
                      }
                    >
                      <IconFolder size={17} /> Browse
                    </button>
                  </div>
                </div>
              </fieldset>
              <div className="setup-actions">
                <button
                  className="button primary"
                  type="submit"
                  disabled={busy}
                >
                  <IconFolder size={17} /> Add library
                </button>
                {error && (
                  <button
                    className="button secondary"
                    type="button"
                    disabled={busy}
                    onClick={() => setSignedIn(false)}
                  >
                    Sign in again
                  </button>
                )}
              </div>
            </form>
          )}
        </section>
      </div>
    </main>
  );
}
