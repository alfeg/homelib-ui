# Build context is the repo root: docker build -f server/Dockerfile .
FROM --platform=$BUILDPLATFORM node:lts-alpine AS ui-build

WORKDIR /src/web/inpx-parser
COPY web/inpx-parser/package*.json ./
RUN npm ci
COPY web/inpx-parser/ ./
RUN npm run build

WORKDIR /src/web/MyHomeLib.Ui
COPY web/MyHomeLib.Ui/package*.json ./
RUN npm ci
COPY web/MyHomeLib.Ui/ ./
RUN npm run build

FROM --platform=$BUILDPLATFORM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src

# .git is not in the build context, so the commit shown in the /m footer is passed in:
#   docker compose build --build-arg GIT_SHA=$(git rev-parse HEAD)
ARG GIT_SHA=

COPY server/MyHomeLib.Library/MyHomeLib.Library.csproj server/MyHomeLib.Library/
COPY server/MyHomeLib.Web/MyHomeLib.Web.csproj          server/MyHomeLib.Web/
RUN dotnet restore server/MyHomeLib.Web/MyHomeLib.Web.csproj

COPY server/MyHomeLib.Library/ server/MyHomeLib.Library/
COPY server/MyHomeLib.Web/      server/MyHomeLib.Web/

# Genre label JSON lives with the SPA and is linked into the Web project by its csproj.
COPY web/MyHomeLib.Ui/src/assets/ web/MyHomeLib.Ui/src/assets/

RUN dotnet build server/MyHomeLib.Web/MyHomeLib.Web.csproj -c Release --no-restore -p:BuildClientApp=false \
	-p:SourceRevisionId=$GIT_SHA

COPY --from=ui-build /src/web/MyHomeLib.Ui/dist/ server/MyHomeLib.Web/wwwroot/
RUN dotnet publish server/MyHomeLib.Web/MyHomeLib.Web.csproj -c Release --self-contained false -o /app \
	-p:BuildClientApp=false -p:SourceRevisionId=$GIT_SHA

FROM mcr.microsoft.com/dotnet/aspnet:10.0 AS runtime
WORKDIR /app
COPY --from=build /app .

ENV ASPNETCORE_URLS=http://+:8080
ENV DOTNET_gcServer=0
ENV DOTNET_GCHeapHardLimitPercent=35
ENV DOTNET_GCConserveMemory=9
ENV DOTNET_GCRetainVM=0
EXPOSE 8080

ENTRYPOINT ["dotnet", "MyHomeLib.Web.dll"]
