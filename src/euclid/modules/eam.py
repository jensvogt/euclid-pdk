"""EAM - euclid's access management module: login, users, groups, accounts, namespaces, keys.

Two objects. :class:`EuclidEam` is the login builder: it collects the server, the credentials and
the options, and hands back a session. :class:`EuclidSession` is that session - the authenticated
client every other call goes through, and the thing that holds the token and the access key the
login produced.

The split exists because logging in and being logged in need different arguments. A builder that
also carried the operations would let a caller write ``.list_users()`` on an object that has not
authenticated yet, and a session that also carried the login options would have a namespace field
that means one thing before login and another after.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Callable, Mapping

from ..auth import SignableRequest, SigningScheme
from ..credentials import CachedCredentials, is_token_valid
from ..credentials import load as load_credentials
from ..credentials import save as save_credentials
from ..credentials import update_namespace as update_cached_namespace
from ..dto.eam import (AccessKey, Account, CopyUserGroupResult, CopyUserResult,
                       CreateAccessKeyResult, Grant, ListAccountsResult,
                       ListGrantsResult, ListMyAccountsResult, ListNamespacesResult, ListRolesResult,
                       ListUserGroupsResult,
                       ListUsersResult, LoginResult, Namespace, PermissionCheck,
                       PermissionVocabulary, Role, User, UserGroup)
from ..exceptions import EuclidAuthenticationError, EuclidServiceError
from ..match import PREFIX, with_match
from ..http.client import DEFAULT_CA_CERT_PATH, DEFAULT_TIMEOUT, EuclidHttpClient
from ..url import authority_of, host_header_of, scheme_of, strip_trailing_slash

if TYPE_CHECKING:  # pragma: no cover - the runtime imports are inside the methods that need them
    from .ead import EuclidEad
    from .eag import EuclidEag
    from .eds import EuclidEds
    from .eap import EuclidEap
    from .ees import EuclidEes
    from .ekm import EuclidEkm
    from .ekv import EuclidEkv
    from .emo import EuclidEmo
    from .ens import EuclidEns
    from .eqs import EuclidEqs
    from .esm import EuclidEsm
    from .ess import EuclidEss
    from .ets import EuclidEts

__all__ = ["EuclidEam", "EuclidSession", "TARGET", "AUTH_AUTO", "AUTH_SIGNATURE", "AUTH_BEARER",
           "BUILTIN_ROLES", "EVERY_PERMISSION", "ALL_NAMESPACES", "ALL_RESOURCES"]

TARGET = "eam"

#: Authenticate with a signature when there is an access key to sign with, and with the bearer
#: token otherwise. euclid accepts either for every action (``HttpActionServer::Authenticate``).
AUTH_AUTO = "auto"
#: Always sign. Fails loudly if the session has no access key, rather than quietly falling back to
#: a token - which is what a caller who asked for signatures wants to know about.
AUTH_SIGNATURE = "signature"
#: Always present the bearer token, even when an access key is available.
AUTH_BEARER = "bearer"

#: The roles every installation has without anybody creating them, so that granting somebody the
#: right to publish does not mean writing out most of the vocabulary. They are computed rather than
#: stored - the first three from the vocabulary by rule, so a module that gains an action gains it
#: in them on the next build - which is why none of them can be created, changed or deleted.
#:
#: ``account-administrator`` is everything within one account, and is the strongest thing a role can
#: say; ``operator`` is everything but the ``delete-`` and ``purge-`` actions and ``eam``;
#: ``reader`` is the ``list-``, ``get-`` and ``describe-`` actions; ``publisher`` and ``consumer``
#: are the two ends of a queue or topic; ``application`` is what EAP gives a deployed application,
#: and is meant to be granted with an explicit resource list; ``transfer`` is what an FTP or SFTP
#: client needs - see :mod:`euclid.modules.ets`.
#:
#: There is deliberately no ``administrator`` role: installation administration is membership of the
#: ``administrator`` user group, which is not a grant and is not scoped to an account.
BUILTIN_ROLES = ("account-administrator", "operator", "reader", "publisher", "consumer",
                 "application", "transfer")

#: Every action of every bindable module. One of the two wildcards a permission may use, the other
#: being ``"<module>:*"``; there is no ``ens:read-*``, because somebody would have to decide whether
#: ``get-message-count`` is a read. It does not reach ``emm`` or ``emd``, which no role can name at
#: all - see :meth:`EuclidSession.list_permissions`.
EVERY_PERMISSION = "*:*"

#: What a grant's ``namespaces`` says to apply it in every namespace of the account.
ALL_NAMESPACES = ("*",)

#: What a grant's ``resources`` says to apply it to every resource, rather than to named ERNs.
ALL_RESOURCES = ("*",)


class EuclidEam:
    """Builder for authenticating against a euclid server.

    >>> session = EuclidEam.for_server("https://euclid.example.com").credentials("jens", "secret").login()
    """

    def __init__(self, base_url: str) -> None:
        self._base_url = strip_trailing_slash(base_url)
        self._login_path = "/"
        self._username: str | None = None
        self._email: str | None = None
        self._password: str | None = None
        self._namespace: str | None = None
        # Applied only when the file is actually there, so this default is a no-op on a machine
        # with no euclid deployment and the right thing on one that has.
        self._ca_cert_path: str | None = DEFAULT_CA_CERT_PATH
        self._verify = True
        self._timeout = DEFAULT_TIMEOUT
        self._signing_scheme = SigningScheme.SIGV4
        self._auth = AUTH_AUTO
        self._use_cache = True

    @staticmethod
    def for_server(base_url: str) -> "EuclidEam":
        """Targets a euclid server, e.g. ``https://euclid.example.com``."""
        if not base_url:
            raise ValueError("base_url must not be empty")
        return EuclidEam(base_url)

    # -- builder -----------------------------------------------------------------------------

    def username(self, username: str) -> "EuclidEam":
        """The user ID to log in as."""
        self._username = username
        return self

    def email(self, email: str) -> "EuclidEam":
        """The email address to log in with, when there is no user ID.

        The server resolves the user by ID first and only falls back to the email, so setting both
        silently ignores the email; :meth:`login` sends whichever one identifies the account.
        """
        self._email = email
        return self

    def password(self, password: str) -> "EuclidEam":
        """The password."""
        self._password = password
        return self

    def credentials(self, username: str, password: str) -> "EuclidEam":
        """User ID and password together."""
        return self.username(username).password(password)

    def namespace(self, namespace: str) -> "EuclidEam":
        """The namespace to make active once login succeeds.

        Applied with a follow-up ``change-namespace`` call, mirroring euclid-cli's
        ``eam login --namespace``, and applied whether the login was fresh or served from the
        cache - a cached session may have been established before this was ever asked for, or
        scoped to a different namespace.
        """
        self._namespace = namespace
        return self

    def login_path(self, path: str) -> "EuclidEam":
        """The path to post the login to. ``/`` unless a deployment puts the gateway elsewhere."""
        self._login_path = path if path.startswith("/") else "/" + path
        return self

    def ca_cert_path(self, path: str | None) -> "EuclidEam":
        """A PEM CA certificate to trust alongside the system store, or None for the store alone."""
        self._ca_cert_path = path
        return self

    def verify(self, verify: bool) -> "EuclidEam":
        """Whether to verify the server's certificate. Turn it off for development servers only."""
        self._verify = verify
        return self

    def timeout(self, seconds: float) -> "EuclidEam":
        """How long to wait for a response, in seconds."""
        self._timeout = seconds
        return self

    def signing_scheme(self, scheme: SigningScheme) -> "EuclidEam":
        """Which signing scheme the session signs with. SigV4 unless told otherwise, as euclid's
        server has understood that one from the start."""
        self._signing_scheme = scheme
        return self

    def auth(self, mode: str) -> "EuclidEam":
        """How the session authenticates: :data:`AUTH_AUTO`, :data:`AUTH_SIGNATURE` or
        :data:`AUTH_BEARER`."""
        if mode not in (AUTH_AUTO, AUTH_SIGNATURE, AUTH_BEARER):
            raise ValueError(f"auth must be one of {AUTH_AUTO!r}, {AUTH_SIGNATURE!r}, {AUTH_BEARER!r}")
        self._auth = mode
        return self

    def use_cache(self, use_cache: bool) -> "EuclidEam":
        """Whether ``~/.euclid/credentials`` may be read and written. On by default, which is what
        makes a login shared with euclid-cli and euclid-jdk."""
        self._use_cache = use_cache
        return self

    # -- login -------------------------------------------------------------------------------

    def login(self) -> "EuclidSession":
        """Authenticates, and returns the session every other call goes through.

        A still-valid cached session for this server is reused rather than re-authenticating, so
        calling this repeatedly costs nothing after the first time. Pass ``use_cache(False)`` to
        force a fresh login.

        :raises EuclidAuthenticationError: if the server refuses the credentials.
        :raises ValueError: if no password, or neither a username nor an email, was set and there
            is no cached session to fall back on.
        """
        cached = self._cached_session()
        if cached is not None:
            if self._namespace is not None and self._namespace != cached.namespace:
                cached.change_namespace(self._namespace)
            return cached

        if not self._username and not self._email:
            raise ValueError("username or email must be set before calling login()")
        if self._password is None:
            raise ValueError("password must be set before calling login()")

        # Only one identifier goes out: the server takes the user ID when it is present and only
        # falls back to the email, so sending both would silently ignore the email.
        request = {
            "userId": self._username or "",
            "password": self._password,
            "email": "" if self._username else (self._email or ""),
        }
        body = json.dumps(request)

        client = self._new_client()
        try:
            response = client.post(self._base_url + self._login_path, body, TARGET, "login",
                                   {"Content-Type": "application/json"})
        finally:
            client.close()

        if not response.ok:
            raise EuclidAuthenticationError(response.status, response.text)

        result = LoginResult.from_json(response.json())
        session = EuclidSession(
            base_url=self._base_url, token=result.token, user_id=result.metadata.user,
            account_id=result.metadata.account_id, region=result.metadata.region,
            access_key_id=result.access_key_id, secret_access_key=result.secret_access_key,
            is_admin=result.is_admin, namespace="", raw=result.raw, ca_cert_path=self._ca_cert_path,
            verify=self._verify, timeout=self._timeout, signing_scheme=self._signing_scheme,
            auth=self._auth, cache=self._use_cache)

        if self._namespace:
            session.change_namespace(self._namespace)
        if self._use_cache:
            save_credentials(session.to_cached_credentials())
        return session

    def _cached_session(self) -> "EuclidSession | None":
        """A session rebuilt from ``~/.euclid/credentials``, if one is cached for this server and
        its token has not expired."""
        if not self._use_cache:
            return None
        cached = load_credentials()
        if cached is None or not cached.token or cached.base_url != self._base_url:
            return None
        if not is_token_valid(cached.token):
            return None
        return EuclidSession(
            base_url=self._base_url, token=cached.token, user_id=cached.user_id,
            account_id=cached.account_id, region=cached.region, access_key_id=cached.access_key_id,
            secret_access_key=cached.secret_access_key, is_admin=cached.is_admin,
            namespace=cached.namespace, raw=cached.raw, ca_cert_path=self._ca_cert_path,
            verify=self._verify, timeout=self._timeout, signing_scheme=self._signing_scheme,
            auth=self._auth, cache=self._use_cache)

    def _new_client(self) -> EuclidHttpClient:
        return EuclidHttpClient(self._ca_cert_path, self._timeout, self._verify)


class EuclidSession:
    """An authenticated session, and every EAM operation that needs one.

    Holds two credentials, because the server accepts two. The bearer token is what a login always
    produces; the access key and secret are what it produces when the user has one, and they are
    what a signature is made with. Which of the two a request presents is decided per session by
    ``auth`` - see :data:`AUTH_AUTO`.

    Sessions are mutable: :meth:`change_namespace` changes this session rather than returning a new
    one, since the namespace is a property of what the caller is doing next, not of the login.
    """

    def __init__(self, *, base_url: str, token: str, user_id: str, account_id: str, region: str,
                 access_key_id: str, secret_access_key: str, is_admin: bool, namespace: str,
                 raw: dict[str, Any], ca_cert_path: str | None, verify: bool, timeout: float,
                 signing_scheme: SigningScheme, auth: str, cache: bool) -> None:
        self.base_url = base_url
        self.token = token
        self.user_id = user_id
        self.account_id = account_id
        self.region = region
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.is_admin = is_admin
        self.namespace = namespace
        self.raw = raw
        self.signing_scheme = signing_scheme
        self.auth = auth

        #: Where the bearer token comes from, when it does not simply come from :attr:`token`.
        #:
        #: A process that runs for days holds a token that does not last that long. euclid rewrites
        #: an application's credentials file before the token in it expires, so an application that
        #: cached the first token it saw would start collecting 401s about an hour in. Setting this
        #: to something that re-reads that file makes the session follow the rotation, and is what
        #: the retry on "credentials expired" then has something new to retry with.
        self.token_provider: Callable[[], str] | None = None

        self._cache = cache
        self._host_header = host_header_of(base_url)
        self._scheme = scheme_of(base_url)
        # Kept so that a module client this session hands out - see :meth:`esm` - reaches the same
        # server on the same terms, rather than having to be told the connection settings again.
        self._ca_cert_path = ca_cert_path
        self._timeout = timeout
        self._verify = verify
        self._modules: dict[str, Any] = {}
        self._client = self.new_client(lambda action, body: self.auth_headers(TARGET, action, body))

    # -- identity ----------------------------------------------------------------------------

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"EuclidSession(user_id={self.user_id!r}, account_id={self.account_id!r}, "
                f"region={self.region!r}, namespace={self.namespace!r}, is_admin={self.is_admin!r})")

    def to_cached_credentials(self) -> CachedCredentials:
        """This session in the shape ``~/.euclid/credentials`` holds it."""
        return CachedCredentials(
            token=self.token, user_id=self.user_id, account_id=self.account_id, region=self.region,
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key,
            is_admin=self.is_admin, base_url=self.base_url, namespace=self.namespace or "")

    def close(self) -> None:
        """Releases the connections this session was holding, its module clients' included."""
        self._client.close()
        for module in self._modules.values():
            module.close()

    def __enter__(self) -> "EuclidSession":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- users -------------------------------------------------------------------------------

    def list_users(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                   sort_column: str = "userId", sort_direction: str = "asc",
                   match_type: str = PREFIX) -> ListUsersResult:
        """One page of users, and how many exist in total.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListUsersResult.from_json(self._call("list-users", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}, match_type)))

    def get_user(self, user_id: str) -> User:
        """One user, by the id they are known by.

        What comes back is exactly what :meth:`list_users` describes each of its own with, so this
        is the single-user form of a listing rather than another view of one.

        The id rather than the ERN, because that is what everything else names a user with: a
        grant's principal, an application's technical identity, the audit trail's ``userId``
        column. A user of another account is a 404, the way a listing would not have shown them.
        """
        return User.from_json(self._call("get-user", {"userId": user_id}).get("user"))

    def register(self, user_id: str, password: str, email: str = "", account_id: str = "",
                 region: str = "", is_admin: bool = False) -> User:
        """Creates a user. ``account_id`` and ``region`` default to this session's own."""
        response = self._call("register", {
            "userId": user_id, "password": password, "email": email,
            "accountId": account_id or self.account_id, "region": region or self.region,
            "isAdmin": is_admin})
        return User.from_json(response.get("user"))

    def delete_user(self, user_id: str) -> None:
        """Deletes a user."""
        self._call("delete-user", {"userId": user_id})

    def copy_user(self, user_id: str, new_user_id: str, password: str, email: str) -> CopyUserResult:
        """Makes a new user who stands where an existing one stands. Administrator only.

        The account, region and login switch come along, and so do the original's grants and group
        memberships - which is :meth:`register` plus every grant and group-add the original ever
        had, in one call, and why it is an administrator's. The id, password and email are the new
        user's own. Access keys, a federated identity and sessions stay with the original, since
        each of them is a way of *being* the original.

        :param email: required, because an email is unique across users - the original's cannot be
            shared, and an empty one collides with the next empty one.
        :raises ValueError: if the password or email is empty, or the new id is the original's -
            each refused by the server too.

        Refused with HTTP 404 when there is no such user, and 409 when the new id or the email is
        already somebody's.
        """
        if not password:
            raise ValueError("the new user needs a password of their own")
        if not email:
            raise ValueError("the new user needs an email of their own: an email is unique across users")
        if user_id == new_user_id:
            raise ValueError(f"new_user_id is the id of the user being copied: {user_id}")
        return CopyUserResult.from_json(self._call("copy-user", {
            "userId": user_id, "newUserId": new_user_id, "password": password, "email": email}))

    # -- passwords ---------------------------------------------------------------------------
    #
    # One server action ("change-password") behind two methods, because it does two things and
    # which of them it does is decided by whether a user is named. Wrapped as two so that neither
    # can be reached by accident: a reset is not a change with the old password left out, and a
    # change is not a reset aimed at yourself.

    def change_password(self, old_password: str, new_password: str) -> None:
        """Changes this session's own password.

        The old password is what proves the change may be made - a token alone is not enough, so
        one left behind cannot be turned into the account itself.

        This session keeps working: its bearer token is verified against the server's signing
        secret rather than against the password, so it stays valid until it expires, and the new
        password is what the next login wants. Access keys are untouched.

        Raises :class:`EuclidServiceError` if the old password is wrong (403), or if this user does
        not log in with a password at all (409) - a federated identity or an application's
        technical principal.
        """
        # No userId: the server reads an absent one as "mine", which is all this method means.
        self._call("change-password", {"oldPassword": old_password, "newPassword": new_password})

    def reset_password(self, user_id: str, new_password: str) -> None:
        """Resets another user's password. Administrator only.

        No old password, because an administrator is not supposed to know one; being an
        administrator is the proof instead.

        Aiming this at yourself raises :class:`ValueError` rather than reaching the server, which
        reads a request naming yourself as the *change* and would refuse it for the old password it
        did not get - a confusing way to learn you wanted :meth:`change_password`.
        """
        if user_id == self.user_id:
            raise ValueError("reset_password() is for another user's password; "
                             "use change_password(old_password, new_password) for your own")
        self._call("change-password", {"userId": user_id, "newPassword": new_password})

    def change_email(self, user_id: str, email: str) -> User:
        """Changes a user's email address, and returns them as they now stand. Administrator only.

        The server checks the shape of the address - one ``@`` with something either side, a dot in
        the domain, no whitespace - and refuses anything else with HTTP 400. That is a sanity check
        rather than verification: nothing is sent to the address, so a well-formed one that nobody
        reads is accepted.
        """
        return User.from_json(self._call("change-email", {
            "userId": user_id, "email": email}).get("user", {}))

    def change_userid(self, user_id: str, new_user_id: str) -> User:
        """Renames a user, and returns them as they now stand. Administrator only.

        The id is not a label: it is what a grant's principal names, what an application's
        technical identity is, and what the audit trail's ``userId`` column holds. The server moves
        what it can follow and refuses the rename outright when something would be left pointing at
        a user that no longer exists, rather than renaming and leaving the rest behind.

        Raises :class:`EuclidServiceError` if there is no such user (404), if the new id is taken
        (409), or if the rename cannot be carried through (409). Giving the id the user already has
        is a 400 rather than a quiet success.
        """
        return User.from_json(self._call("change-userid", {
            "userId": user_id, "newUserId": new_user_id}).get("user", {}))

    def list_my_accounts(self) -> ListMyAccountsResult:
        """The accounts this session may work in, and which one is its home.

        Not :meth:`list_accounts`, which is every account in the installation and administrator
        only. This is the caller's own reachable set - their home account plus wherever a grant
        takes them - so it is the listing a client offers somebody choosing where to work.

        ``home_account_id`` is always among them, and is what to select when the user has not said.
        An account a grant reaches but whose record the caller may not read comes back with its id
        and little else, which is the honest rendering of "you may work here but not inspect it".
        """
        return ListMyAccountsResult.from_json(self._call("list-my-accounts", {}))

    # -- namespace scoping -------------------------------------------------------------------

    def change_namespace(self, namespace: str) -> "EuclidSession":
        """Switches the namespace every namespace-scoped call is restricted to, until changed again.

        The server validates it against the current account and the caller's grants, so this is a
        round trip rather than a local assignment. An empty string clears the scope.

        Returns self, so it can be chained onto a login.
        """
        self._call("change-namespace", {"namespace": namespace})
        self.namespace = namespace
        if self._cache:
            update_cached_namespace(self.base_url, namespace)
        return self

    # -- access keys -------------------------------------------------------------------------

    def create_access_key(self) -> CreateAccessKeyResult:
        """Creates an access key for this session's user.

        The secret comes back here and nowhere else - :meth:`list_access_keys` will never show it
        again - so a caller that does not store it has to create another key.
        """
        return CreateAccessKeyResult.from_json(self._call("create-access-key"))

    def list_access_keys(self) -> list[AccessKey]:
        """This user's own access keys, without their secrets."""
        keys = self._call("list-access-keys").get("accessKeys")
        return [AccessKey.from_json(k) for k in keys] if isinstance(keys, list) else []

    def delete_access_key(self, access_key_id: str) -> None:
        """Deletes one of this user's own access keys."""
        self._call("delete-access-key", {"accessKeyId": access_key_id})

    # -- user groups -------------------------------------------------------------------------

    def create_user_group(self, name: str, description: str = "") -> UserGroup:
        """Creates an empty user group. Administrator only."""
        return UserGroup.from_json(self._call("create-user-group", {
            "name": name, "description": description}).get("userGroup"))

    def copy_user_group(self, name_or_ern: str, new_name: str) -> CopyUserGroupResult:
        """Makes a new user group that is everything an existing one is. Administrator only.

        Every member and every grant of the original comes along. What does not is what a *name*
        means: a copy of the administrators group has its members and grants, and makes nobody an
        administrator, because administrator status is membership of the group called that.

        :param new_name: a name, not an ERN - the ERN is made from it.
        :raises ValueError: if ``new_name`` is an ERN.

        Refused with HTTP 404 when there is no such group, and 409 when the new name is taken.
        """
        if new_name.startswith("ern:"):
            raise ValueError("new_name is a name, not an ERN - the ERN is built from it")
        return CopyUserGroupResult.from_json(self._call("copy-user-group", {
            "name": name_or_ern, "newName": new_name}))

    def list_user_groups(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                         sort_column: str = "name", sort_direction: str = "asc",
                         match_type: str = PREFIX) -> ListUserGroupsResult:
        """One page of user groups, and how many exist in total.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListUserGroupsResult.from_json(self._call("list-user-groups", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}, match_type)))

    def get_user_group(self, name_or_ern: str) -> UserGroup:
        """One user group, by name or by ERN, with its members.

        What comes back is exactly what :meth:`list_user_groups` describes each of its own with,
        member ids included, so this is the single-group form of a listing rather than another
        view of one.

        A value starting with ``ern:`` is taken as an ERN; anything else is a name. Groups are
        installation-wide rather than scoped to an account, so a name identifies one without
        further qualification, and the ERN is accepted only because that is what a grant's
        principal carries.
        """
        payload = {"ern": name_or_ern} if name_or_ern.startswith("ern:") else {"name": name_or_ern}
        return UserGroup.from_json(self._call("get-user-group", payload).get("userGroup"))

    def add_user_to_user_group(self, user_group: str, user: str) -> None:
        """Adds a user to a group. Both are ERNs."""
        self._call("user-group-add-user", {"userGroup": user_group, "user": user})

    def remove_user_from_user_group(self, user_group: str, user: str) -> None:
        """Removes a user from a group. Both are ERNs."""
        self._call("user-group-remove-user", {"userGroup": user_group, "user": user})

    def delete_user_group(self, name: str) -> None:
        """Deletes a user group. Administrator only."""
        self._call("delete-user-group", {"name": name})

    # -- accounts ----------------------------------------------------------------------------

    def create_account(self, account_id: str, name: str, description: str = "") -> Account:
        """Creates an account. Administrator only - account creation is platform-level and is not
        delegated to account owners."""
        return Account.from_json(self._call("create-account", {
            "accountId": account_id, "name": name, "description": description}).get("account"))

    def get_account(self, account_id_or_ern: str) -> Account:
        """One account, by account ID or by ERN.

        What comes back is exactly what :meth:`list_accounts` describes each of its own with, so
        this is the single-account form of a listing rather than another view of one.

        An account is named by its ID rather than by its name: the ID is what an ERN's fourth
        field carries and what every resource in the installation is scoped by, while the name is
        descriptive and addresses nothing. A value starting with ``ern:`` is taken as an ERN and
        names the same account. Administrator only.
        """
        payload = ({"ern": account_id_or_ern} if account_id_or_ern.startswith("ern:")
                   else {"accountId": account_id_or_ern})
        return Account.from_json(self._call("get-account", payload).get("account"))

    def list_accounts(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                      sort_column: str = "accountId", sort_direction: str = "asc",
                      match_type: str = PREFIX) -> ListAccountsResult:
        """One page of accounts, and how many exist in total.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListAccountsResult.from_json(self._call("list-accounts", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}, match_type)))

    def delete_account(self, account_id: str) -> None:
        """Deletes an account. Administrator only, and it must have no namespaces or grants left."""
        self._call("delete-account", {"accountId": account_id})

    # -- namespaces --------------------------------------------------------------------------

    def create_namespace(self, account_id: str, name: str, description: str = "") -> Namespace:
        """Creates a namespace under an account. Requires admin rights on that account."""
        return Namespace.from_json(self._call("create-namespace", {
            "accountId": account_id, "name": name, "description": description}).get("namespace"))

    def get_namespace(self, account_id: str, name_or_ern: str) -> Namespace:
        """One namespace, by its name within an account or by its ERN.

        A name is unique only within its account, so it takes both; a value starting with ``ern:``
        carries the account itself, and ``account_id`` is then not used.

        One this user may not work in is refused with HTTP 404 exactly like one that does not
        exist, so asking does not reveal which namespaces an account has.
        """
        payload = ({"ern": name_or_ern} if name_or_ern.startswith("ern:")
                   else {"accountId": account_id, "name": name_or_ern})
        return Namespace.from_json(self._call("get-namespace", payload).get("namespace"))

    def list_namespaces(self, account_id: str, prefix: str = "", page_size: int = 10, page_index: int = 0,
                        sort_column: str = "name", sort_direction: str = "asc",
                        match_type: str = PREFIX) -> ListNamespacesResult:
        """One page of an account's namespaces, and how many exist in total.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListNamespacesResult.from_json(self._call("list-namespaces", with_match({
            "accountId": account_id, "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}, match_type)))

    def delete_namespace(self, account_id: str, name: str) -> None:
        """Deletes a namespace. Requires admin rights on the account, and no grants may remain."""
        self._call("delete-namespace", {"accountId": account_id, "name": name})

    # -- roles -------------------------------------------------------------------------------

    def create_role(self, name: str, permissions: list[str], description: str = "") -> Role:
        """Creates a role of this account: a named set of permissions, and nothing else.

        A role grants; nothing subtracts. What a principal may do is the union of every role
        granted to them and to the groups they belong to, which is what makes "why can they do
        that" answerable by reading rather than by working out an order of precedence.

        :param permissions: ``<module>:<action>`` pairs, exactly as they travel on the wire -
            ``ens:publish-message``, ``eqs:receive-messages``. Two wildcards and no others:
            ``ens:*`` for one module, :data:`EVERY_PERMISSION` for all of them.
            :meth:`list_permissions` is the whole vocabulary.
        :raises ValueError: if no permission is given. A role with none grants nothing, which is a
            mistake rather than a configuration, and the server says so too.

        The server refuses a permission no module answers, and refuses one of the built-in names -
        a stored role may not shadow a built-in, since a grant resolves the account's own roles
        first and would silently replace it for that account alone.
        """
        if not permissions:
            raise ValueError("a role with no permissions grants nothing; give it at least one")
        return Role.from_json(self._call("create-role", {
            "name": name, "description": description, "permissions": permissions}).get("role", {}))

    def update_role(self, name: str, permissions: list[str], description: str = "") -> Role:
        """Replaces a role's permissions, and returns it as it now stands.

        Replaces rather than merges: a permission left out is taken away, which is the only way to
        narrow a role at all. Read it with :meth:`get_role` first if the intent is to add one.

        The built-ins cannot be changed - they are computed from the vocabulary rather than stored,
        so a module that gains an action gains it in ``reader`` and ``operator`` on the next build,
        and an edited copy would go stale instead.

        :raises ValueError: if no permission is given, for the reason :meth:`create_role` gives.
        """
        if not permissions:
            raise ValueError("a role with no permissions grants nothing; give it at least one")
        return Role.from_json(self._call("update-role", {
            "name": name, "description": description, "permissions": permissions}).get("role", {}))

    def get_role(self, name: str) -> Role:
        """One role and its permissions - the account's own first, then the built-ins.

        That order is the one a grant resolves in, so what comes back is what a grant of this name
        would actually use rather than what the two lookups might separately say.
        """
        return Role.from_json(self._call("get-role", {"name": name}).get("role", {}))

    def list_roles(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                   sort_column: str = "name", sort_direction: str = "asc",
                   include_builtin: bool = True, match_type: str = PREFIX) -> ListRolesResult:
        """The roles that can be granted here: the built-ins, then this account's own.

        The built-ins come first and sit outside the paging - see
        :class:`~euclid.dto.eam.ListRolesResult` - and ``include_builtin=False`` leaves them out
        for a caller listing only what this account wrote. The search text filters both alike.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListRolesResult.from_json(self._call("list-roles", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction,
            "includeBuiltin": include_builtin}, match_type)))

    def delete_role(self, name: str) -> None:
        """Deletes a role of this account.

        Refused while any grant still names it, rather than cascading: deleting a role out from
        under its grants would leave grants that quietly do nothing, and taking away somebody's
        access is a decision to make on purpose. ``list_grants(role=name)`` is who holds it.

        The built-ins cannot be deleted either.
        """
        self._call("delete-role", {"name": name})

    # -- grants ------------------------------------------------------------------------------

    def grant_role(self, role: str, principal: str, namespaces: list[str] | None = None,
                   resources: list[str] | None = None, account_id: str = "") -> Grant:
        """Gives a role to a user or a user group, scoped.

        Replaced ``grant_namespace_access``: access to a namespace is now a role granted in it, so
        the same call says *what* the principal may do there as well as *where*.

        :param role: a role of the account, or one of the built-ins - see :data:`BUILTIN_ROLES`.
        :param principal: a user ERN or a user-group ERN. One argument for both, because the ERN
            says which.
        :param namespaces: namespaces of the account it applies in; :data:`ALL_NAMESPACES`, the
            default, means every one of them.
        :param resources: ERN patterns it applies to, each exact or ending in ``*``;
            :data:`ALL_RESOURCES`, the default, means every resource.
        :param account_id: the account to grant in, your own unless given. Naming another needs
            administrator rights on it.
        :returns: the grant, whose ``grant_id`` is what :meth:`revoke_role` takes.
        :raises ValueError: if ``namespaces`` is given as an empty list. That grants nothing at
            all, and passing it is a mistake rather than a scoping - say
            :data:`ALL_NAMESPACES` for every namespace of the account.

        The role and the principal both have to exist at this moment: a grant naming either one
        that does not is inert, and nobody would find out until somebody was refused something
        they had been told they had.
        """
        if namespaces is not None and not namespaces:
            raise ValueError("namespaces is required; use ALL_NAMESPACES for every namespace of "
                             "the account")
        return Grant.from_json(self._call("grant-role", {
            "role": role, "principal": principal, "accountId": account_id,
            "namespaces": namespaces if namespaces is not None else list(ALL_NAMESPACES),
            "resources": resources if resources is not None else list(ALL_RESOURCES)}).get(
                "grant", {}))

    def revoke_role(self, grant_id: str) -> None:
        """Removes one grant, by its own id.

        Not by role and principal: the same role may be granted to the same principal twice with
        different scope, and revoking has to say which. :meth:`list_grants` shows the ids.
        """
        self._call("revoke-role", {"grantId": grant_id})

    def list_grants(self, principal: str = "", role: str = "", account_id: str = "",
                    page_size: int = 0, page_index: int = 0, sort_column: str = "principal",
                    sort_direction: str = "asc") -> ListGrantsResult:
        """Lists grants: by principal, by role, or - giving neither - a whole account.

        The two questions this model exists to answer are "what may they do" and "who can do this";
        giving neither answers a third, "what is granted here at all", which is what an overview
        wants and what one request per user would otherwise cost.

        Note that ``principal`` shows that principal's *own* grants and not those of the groups it
        belongs to, which is a different question - :meth:`check_permission` answers the combined
        one.

        The whole-account listing is the one that grows: it is one row per principal per role. It
        is paged with ``page_size``, which defaults to 0 and returns everything.
        ``ListGrantsResult.total`` is how many grants match the filter rather than how many this
        page holds, so it is what says whether there is another page. Results are ordered by
        ``sort_column`` whether or not they are paged, because paging an unordered collection can
        show the same grant on two pages and never show another.
        """
        return ListGrantsResult.from_json(self._call("list-grants", {
            "principal": principal, "role": role, "accountId": account_id,
            "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}))

    def check_permission(self, user_id: str, target: str, action: str, namespace: str = "",
                         resource_ern: str = "") -> PermissionCheck:
        """Asks whether a user would be allowed to do something, and says why.

        The verdict, what decided it, and the role whose grant did - counting the grants of every
        group the user belongs to, which is what :meth:`list_grants` on the user alone does not.

        ``target`` and ``action`` are the pair that travels on the wire: ``check_permission(user,
        "ens", "publish-message")``.
        """
        return PermissionCheck.from_json(self._call("check-permission", {
            "userId": user_id, "target": target, "action": action,
            "namespace": namespace, "resourceErn": resource_ern}))

    def list_permissions(self) -> PermissionVocabulary:
        """Every permission a role can hold, as ``<module>:<action>``.

        Generated from what the modules actually dispatch, so it is exactly what can be granted -
        and the two modules that are never grantable, ``emd`` and ``emm``, are named separately
        rather than silently missing.

        The one role action any logged-in user may call: it is the vocabulary rather than
        anybody's access, so asking what *could* be granted asks nothing private.
        """
        return PermissionVocabulary.from_json(self._call("list-permissions", {}))

    # -- monitoring --------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """EAM's own metrics, as the server collects them. Returned unparsed - the shape belongs to
        the monitoring module rather than to EAM."""
        return self._call("get-metrics")

    # -- transport ---------------------------------------------------------------------------

    def call(self, action: str, payload: Mapping[str, Any] | None = None,
             timeout: float | None = None) -> dict[str, Any]:
        """Sends any EAM action, for one this SDK does not wrap yet.

        Public on purpose: a server that gains an action should be reachable without waiting for a
        release here.
        """
        return self._call(action, payload, timeout)

    def _call(self, action: str, payload: Mapping[str, Any] | None = None,
              timeout: float | None = None) -> dict[str, Any]:
        body = json.dumps(dict(payload) if payload else {}).encode("utf-8")
        response = self._client.post(self.base_url + "/", body, TARGET, action,
                                     self.request_headers(TARGET, action, body), timeout)
        if not response.ok:
            raise EuclidServiceError(TARGET, action, response.status, response.text)
        result = response.json()
        return result if isinstance(result, dict) else {"result": result}

    def request_headers(self, target: str, action: str, body: bytes) -> dict[str, str]:
        """Every header a request to one of this session's modules goes out with, signature included.

        Takes the target rather than assuming EAM because the target is signed: a client for
        another module - :meth:`esm` - has to sign for *its* module, and signing here rather than
        in each module client is what keeps one implementation of how this session authenticates.
        """
        headers = self.routing_headers()
        headers.update(self.auth_headers(target, action, body))
        return headers

    def routing_headers(self) -> dict[str, str]:
        """Who is asking and what they are scoped to. Signed, apart from the namespace."""
        headers = {"Content-Type": "application/json", "Host": self._host_header}
        if self.region:
            headers["x-euclid-region"] = self.region
        if self.account_id:
            headers["x-euclid-account-id"] = self.account_id
        if self.user_id:
            headers["x-euclid-user-id"] = self.user_id
        # Not covered by either signature scheme - see euclid.auth.rfc9421.
        if self.namespace:
            headers["x-euclid-namespace"] = self.namespace
        return headers

    def auth_headers(self, target: str, action: str, body: bytes) -> dict[str, str]:
        """The authentication headers alone, rebuilt per request.

        Rebuilt rather than cached because a signature is only valid around the moment it was made,
        and because this is what the client calls again when the server says the credentials it
        just presented had expired.
        """
        if self._should_sign():
            request = SignableRequest("POST", "/")
            request.headers_from(self.routing_headers())
            request.header("x-euclid-target", target)
            request.header("x-euclid-action", action)
            request.set_body(body)
            request.set_scheme(self._scheme)
            self.signing_scheme.sign(request, self.access_key_id, self.secret_access_key,
                                     self.region, target)
            return {name: request.get(name) for name in self.signing_scheme.signature_header_names()}
        return self.bearer_headers()

    def bearer_headers(self) -> dict[str, str]:
        """The bearer token, presented as an ``Authorization`` header.

        Its own method because a request is not always free to sign: ESM's byte-carrying actions
        present the token whatever this session would otherwise do - see
        :class:`euclid.modules.esm.EuclidEsm`.
        """
        return {"Authorization": "Bearer " + self.current_token()}

    def new_client(self, header_factory: Callable[[str, bytes], dict[str, str]]) -> EuclidHttpClient:
        """A connection to this session's server, on the TLS and timeout settings it logged in with.

        The factory is what a request whose credentials expired in flight is rebuilt with, so a
        module client passes the one that rebuilds *its* headers - see :meth:`auth_headers`.
        """
        client = EuclidHttpClient(self._ca_cert_path, self._timeout, self._verify)
        return client.header_factory(header_factory)

    def esm(self) -> "EuclidEsm":
        """ESM - euclid's storage module - on this session's credentials."""
        from .esm import EuclidEsm

        return self._module("esm", EuclidEsm)

    def eqs(self) -> "EuclidEqs":
        """EQS - euclid's queue module - on this session's credentials."""
        from .eqs import EuclidEqs

        return self._module("eqs", EuclidEqs)

    def ens(self) -> "EuclidEns":
        """ENS - euclid's notification module - on this session's credentials."""
        from .ens import EuclidEns

        return self._module("ens", EuclidEns)

    def ekm(self) -> "EuclidEkm":
        """EKM - euclid's key management module - on this session's credentials."""
        from .ekm import EuclidEkm

        return self._module("ekm", EuclidEkm)

    def ess(self) -> "EuclidEss":
        """ESS - euclid's secret store - on this session's credentials."""
        from .ess import EuclidEss

        return self._module("ess", EuclidEss)

    def ekv(self) -> "EuclidEkv":
        """EKV - euclid's key-value store - on this session's credentials."""
        from .ekv import EuclidEkv

        return self._module("ekv", EuclidEkv)

    def eag(self) -> "EuclidEag":
        """EAG - euclid's API gateway - on this session's credentials."""
        from .eag import EuclidEag

        return self._module("eag", EuclidEag)

    def eap(self) -> "EuclidEap":
        """EAP - euclid's application platform - on this session's credentials."""
        from .eap import EuclidEap

        return self._module("eap", EuclidEap)

    def ees(self) -> "EuclidEes":
        """EES - euclid's event service - on this session's credentials."""
        from .ees import EuclidEes

        return self._module("ees", EuclidEes)

    def ets(self) -> "EuclidEts":
        """ETS - euclid's transfer service - on this session's credentials."""
        from .ets import EuclidEts

        return self._module("ets", EuclidEts)

    def emo(self) -> "EuclidEmo":
        """EMO - euclid's monitoring module - on this session's credentials."""
        from .emo import EuclidEmo

        return self._module("emo", EuclidEmo)

    def ead(self) -> "EuclidEad":
        """EAD - euclid's audit trail - on this session's credentials."""
        from .ead import EuclidEad

        return self._module("ead", EuclidEad)

    def eds(self) -> "EuclidEds":
        """EDS - euclid's domain name service - on this session's credentials."""
        from .eds import EuclidEds

        return self._module("eds", EuclidEds)

    def _module(self, name: str, factory: Callable[["EuclidSession"], Any]) -> Any:
        """The one client this session has for a module, built the first time it is asked for.

        One per module rather than one per call, so an application that reaches for
        ``session.eqs()`` inside a loop pays for one connection rather than one per iteration. Each
        follows this session: a :meth:`change_namespace` between two calls scopes the second one,
        and a :attr:`token_provider` set here is the token they present.

        The imports are inside the methods above rather than at module scope because each module
        client needs this module for the session it is built from, and one side of the cycle has to
        be the late one.
        """
        client = self._modules.get(name)
        if client is None:
            client = self._modules[name] = factory(self)
        return client

    def current_token(self) -> str:
        """The bearer token to present now - :attr:`token_provider`'s, or :attr:`token`."""
        return self.token_provider() if self.token_provider is not None else self.token

    def _should_sign(self) -> bool:
        has_key = bool(self.access_key_id and self.secret_access_key)
        if self.auth == AUTH_BEARER:
            return False
        if self.auth == AUTH_SIGNATURE:
            if not has_key:
                raise ValueError("auth='signature' was requested but this session has no access key - "
                                 "the login returned none, so there is nothing to sign with")
            return True
        return has_key

    @property
    def authority(self) -> str:
        """The ``@authority`` this session's signatures are made over, for diagnostics."""
        return authority_of(self.base_url)
