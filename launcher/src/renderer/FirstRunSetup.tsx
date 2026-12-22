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
import {
  useEffect,
  useRef,
  useState,
  type Dispatch,
  type RefObject,
  type SetStateAction,
} from "react";
import iconUrl from "../../../assets/icons/icon.png";
import type {
  BootstrapCredentials,
  EnvironmentConfig,
  EnvironmentKey,
  LauncherState,
  SetupLibrary,
  SetupLibraryInput,
} from "../shared";

const serverAccessOptions = [
  { value: "127.0.0.1", label: "This PC only" },
  { value: "0.0.0.0", label: "This PC and the network" },
];

const mediaTypeOptions = [
  { value: "movies", label: "Movies" },
  { value: "tv_series", label: "TV shows" },
  { value: "music", label: "Music" },
] satisfies { value: SetupLibraryInput["type"]; label: string }[];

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
  const [mode, setMode] = useState<
    "unclaimed" | "ready" | "configuring" | "loading" | "error"
  >("loading");
  useEffect(() => {
    if (!ready) return;
    let active = true;
    window.zenstreamLauncher
      .setupState()
      .then((value) => {
        if (active) setMode(value);
      })
      .catch(() => {
        if (active) setMode("error");
      });
    return () => {
      active = false;
    };
  }, [ready]);
  const launching = ["starting", "stopping", "restarting"].includes(
    state.status,
  );
  const step = ready ? (signedIn ? 2 : 1) : 0;

  /** Authenticate with generated credentials or the user's existing administrator sign-in. */
  function signIn() {
    run(
      async () => {
        const existing = await window.zenstreamLauncher
          .signInForSetup(
            credentials ? undefined : administrator,
            mode === "unclaimed",
          )
          .catch(async (error: unknown) => {
            const updated = await window.zenstreamLauncher
              .setupState()
              .catch(() => null);
            if (updated) setMode(updated);
            throw error;
          });
        setAdministrator({ username: "", password: "" });
        setMode("configuring");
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
        <span
          className="brand-icon"
          aria-hidden="true"
          style={{ backgroundImage: `url("${iconUrl}")` }}
        />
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
            <ServerSettings
              draft={draft}
              busy={busy}
              launching={launching}
              serverError={state.error}
              onField={onField}
              onBrowse={onBrowse}
              onStart={onStart}
              onOpenLogs={onOpenLogs}
            />
          ) : !signedIn ? (
            mode === "loading" ? (
              <p role="status">Checking server setup…</p>
            ) : mode === "error" ? (
              <p role="alert">
                Unable to check setup. Reopen the launcher to retry.
              </p>
            ) : (
              <AdministratorSignIn
                create={mode === "unclaimed"}
                administrator={administrator}
                credentials={credentials}
                busy={busy}
                heading={heading}
                onSignIn={signIn}
                setAdministrator={setAdministrator}
              />
            )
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
            <LibrarySettings
              busy={busy}
              error={error}
              heading={heading}
              libraryDraft={libraryDraft}
              run={run}
              setLibrary={setLibrary}
              setLibraryDraft={setLibraryDraft}
              onSignInAgain={() => setSignedIn(false)}
            />
          )}
        </section>
      </div>
    </main>
  );
}

type ServerSettingsProps = Pick<
  FirstRunSetupProps,
  "draft" | "busy" | "onField" | "onBrowse" | "onStart" | "onOpenLogs"
> & {
  launching: boolean;
  serverError: string | null;
};

/** Collect the data folder and server connection settings before startup. */
function ServerSettings({
  draft,
  busy,
  launching,
  serverError,
  onField,
  onBrowse,
  onStart,
  onOpenLogs,
}: ServerSettingsProps) {
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onStart();
      }}
    >
      <h2 id="setup-heading">Server settings</h2>
      <p>Choose a folder for Orchestrator’s database, artwork, and logs.</p>
      <fieldset disabled={busy || launching}>
        <label htmlFor="setup-data-folder">Data folder</label>
        <div className="input-with-action">
          <input
            id="setup-data-folder"
            value={draft.METADATA_PATH}
            onChange={(event) => onField("METADATA_PATH", event.target.value)}
            required
          />
          <button className="button secondary" type="button" onClick={onBrowse}>
            <IconFolder size={17} /> Browse
          </button>
        </div>

        <ConnectionSettings draft={draft} onField={onField} />
      </fieldset>

      {(launching || serverError) && (
        <p className="setup-feedback" role="status">
          {serverError ?? "Starting Orchestrator…"}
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
        {(launching || serverError) && (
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
  );
}

type AdministratorSignInProps = Pick<
  FirstRunSetupProps,
  "credentials" | "busy"
> & {
  create: boolean;
  administrator: BootstrapCredentials;
  heading: RefObject<HTMLHeadingElement | null>;
  onSignIn: () => void;
  setAdministrator: (credentials: BootstrapCredentials) => void;
};

/** Prompt for an existing sign-in or show the credentials generated by Orchestrator. */
function AdministratorSignIn({
  create,
  administrator,
  credentials,
  busy,
  heading,
  onSignIn,
  setAdministrator,
}: AdministratorSignInProps) {
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onSignIn();
      }}
    >
      <h2 id="setup-heading" ref={heading} tabIndex={-1}>
        {create
          ? "Create your root administrator"
          : credentials
            ? "Save your administrator sign-in"
            : "Sign in as administrator"}
      </h2>
      <p>
        {create
          ? "Use 1–64 letters, numbers, dots, hyphens or underscores for the name. Choose a password with 12–128 printable ASCII characters and no outer spaces."
          : credentials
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
              autoComplete={create ? "new-password" : "current-password"}
              minLength={create ? 12 : undefined}
              maxLength={create ? 128 : undefined}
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
        <button className="button primary" type="submit" disabled={busy}>
          {credentials ? <IconClipboard size={17} /> : <IconKey size={17} />}
          {credentials
            ? "Copy credentials and continue"
            : create
              ? "Create administrator and continue"
              : "Sign in and continue"}
        </button>
      </div>
    </form>
  );
}

type LibrarySettingsProps = Pick<
  FirstRunSetupProps,
  "busy" | "error" | "run"
> & {
  heading: RefObject<HTMLHeadingElement | null>;
  libraryDraft: SetupLibraryInput;
  setLibrary: (library: SetupLibrary) => void;
  setLibraryDraft: Dispatch<SetStateAction<SetupLibraryInput>>;
  onSignInAgain: () => void;
};

/** Collect the name, type, and media folder for the first library. */
function LibrarySettings({
  busy,
  error,
  heading,
  libraryDraft,
  run,
  setLibrary,
  setLibraryDraft,
  onSignInAgain,
}: LibrarySettingsProps) {
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        run(async () => {
          setLibrary(
            await window.zenstreamLauncher.addSetupLibrary(libraryDraft),
          );
        }, "Library added. Orchestrator queued an initial scan.");
      }}
    >
      <h2 id="setup-heading" ref={heading} tabIndex={-1}>
        Add your first media library
      </h2>
      <p>
        Choose a folder that already contains movies, TV shows or music.
        Orchestrator will scan it and make the media available to your ZenStream
        clients.
      </p>
      <fieldset className="setup-library-fields" disabled={busy}>
        <LibraryNameAndType
          libraryDraft={libraryDraft}
          setLibraryDraft={setLibraryDraft}
        />
        <LibraryFolder
          libraryDraft={libraryDraft}
          run={run}
          setLibraryDraft={setLibraryDraft}
        />
      </fieldset>
      <div className="setup-actions">
        <button className="button primary" type="submit" disabled={busy}>
          <IconFolder size={17} /> Add library
        </button>
        {error && (
          <button
            className="button secondary"
            type="button"
            disabled={busy}
            onClick={onSignInAgain}
          >
            Sign in again
          </button>
        )}
      </div>
    </form>
  );
}

/** Show network settings separately from the basic server fields. */
function ConnectionSettings({
  draft,
  onField,
}: Pick<FirstRunSetupProps, "draft" | "onField">) {
  return (
    <details className="setup-network">
      <summary>Connection settings</summary>
      <p>
        Choose whether Orchestrator listens on this PC only or on your network
        as well.
      </p>
      <div className="setup-network-fields">
        <SetupSelect
          label="Server access"
          id="setup-host"
          value={draft.ORCHESTRATOR_HOST}
          options={serverAccessOptions}
          onChange={(host) => onField("ORCHESTRATOR_HOST", host)}
        />
        <label className="setup-field">
          Port
          <input
            id="setup-port"
            inputMode="numeric"
            value={draft.ORCHESTRATOR_PORT}
            onChange={(event) =>
              onField("ORCHESTRATOR_PORT", event.target.value)
            }
          />
        </label>
      </div>
    </details>
  );
}

/** Collect the display name and supported media type for a library. */
function LibraryNameAndType({
  libraryDraft,
  setLibraryDraft,
}: Pick<LibrarySettingsProps, "libraryDraft" | "setLibraryDraft">) {
  return (
    <div className="setup-library-pair">
      <label className="setup-field">
        Library name
        <input
          id="setup-library-name"
          placeholder="My movies"
          required
          value={libraryDraft.name}
          onChange={(event) =>
            setLibraryDraft({ ...libraryDraft, name: event.target.value })
          }
        />
      </label>
      <SetupSelect
        label="Media type"
        id="setup-library-type"
        value={libraryDraft.type}
        options={mediaTypeOptions}
        onChange={(type) => setLibraryDraft({ ...libraryDraft, type })}
      />
    </div>
  );
}

/** Choose the existing folder containing the media for the first library. */
function LibraryFolder({
  libraryDraft,
  run,
  setLibraryDraft,
}: Pick<LibrarySettingsProps, "libraryDraft" | "run" | "setLibraryDraft">) {
  return (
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
  );
}

interface SetupSelectProps<Value extends string> {
  label: string;
  id: string;
  value: Value;
  options: readonly { value: Value; label: string }[];
  onChange: (value: Value) => void;
}

/** Render a labeled choice and accept only the supplied option values. */
function SetupSelect<Value extends string>({
  label,
  id,
  value,
  options,
  onChange,
}: SetupSelectProps<Value>) {
  return (
    <label className="setup-field">
      {label}
      <select
        id={id}
        value={value}
        onChange={(event) => {
          const selected = options.find(
            (option) => option.value === event.target.value,
          );
          if (selected) onChange(selected.value);
        }}
      >
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </label>
  );
}
