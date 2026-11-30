"""NFO generation service for Jellyfin/Emby compatibility."""

import json
import re
import secrets
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import datetime
from xml.dom import minidom

from server.models.nfo import EpisodeNFO, SeasonNFO, TVShowNFO
from server.models.tmdb import TMDBEpisode, TMDBSeason, TMDBSeries

XML_DECLARATION = '<?xml version="1.0" encoding="utf-8" standalone="yes"?>'
_INVALID_XML_CHAR_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]"
)


def _strip_invalid_xml_chars(text: str) -> str:
    """Remove characters that are illegal in XML 1.0 documents."""
    return _INVALID_XML_CHAR_RE.sub("", text)


class NFOService:
    """Service for generating NFO files."""

    @staticmethod
    def _field_enabled(fields: Mapping[str, bool] | None, name: str) -> bool:
        """Return whether an optional NFO field should be emitted."""
        return fields is None or fields.get(name, True)

    @staticmethod
    def _sanitize_tree(elem: ET.Element) -> None:
        """Strip XML 1.0 illegal characters from all text/tail/attribute values in place."""
        for node in elem.iter():
            if node.text is not None:
                node.text = _strip_invalid_xml_chars(node.text)
            if node.tail is not None:
                node.tail = _strip_invalid_xml_chars(node.tail)
            if node.attrib:
                for key, val in list(node.attrib.items()):
                    if isinstance(val, str):
                        node.attrib[key] = _strip_invalid_xml_chars(val)

    def _prettify(self, elem: ET.Element) -> str:
        """
        Return a pretty-printed XML string with proper indentation.

        Args:
            elem: XML element to prettify.

        Returns:
            Pretty-printed XML string with declaration.
        """
        self._sanitize_tree(elem)
        rough_string = ET.tostring(elem, encoding="unicode")
        reparsed = minidom.parseString(rough_string)
        # Get pretty XML without the default declaration
        pretty_xml = reparsed.toprettyxml(indent="  ", encoding=None)
        # Remove the default declaration added by minidom
        lines = pretty_xml.split("\n")
        if lines[0].startswith("<?xml"):
            lines = lines[1:]
        # Remove empty lines
        lines = [line for line in lines if line.strip()]
        return XML_DECLARATION + "\n" + "\n".join(lines)

    def _prettify_with_cdata(self, elem: ET.Element) -> str:
        """
        Return a pretty-printed XML string with CDATA for plot/outline.

        Args:
            elem: XML element to prettify.

        Returns:
            Pretty-printed XML string with CDATA sections.
        """
        self._sanitize_tree(elem)
        # ElementTree/minidom do not provide native CDATA nodes. Replace the
        # selected text with a collision-resistant placeholder before
        # pretty-printing so that already-escaped ``&``/``<`` sequences are
        # never wrapped in CDATA. The placeholder must not occur in any user
        # text, otherwise the final string replacement could alter another
        # field with the same value.
        original_texts = [
            child.text
            for child in elem.iter()
            if child.text is not None
        ]
        while True:
            token = f"__MHTI_CDATA_{secrets.token_hex(16)}__"
            if not any(token in text for text in original_texts):
                break

        placeholders: list[tuple[str, ET.Element, str]] = []
        for index, child in enumerate(elem.iter()):
            if child.tag not in {"plot", "outline"} or child.text is None:
                continue
            placeholder = f"{token}{index}__"
            placeholders.append((placeholder, child, child.text))
            child.text = placeholder

        try:
            result = self._prettify(elem)
        finally:
            for _placeholder, child, original_text in placeholders:
                child.text = original_text

        for placeholder, _child, text in placeholders:
            # ``]]>`` terminates a CDATA section, so split it into adjacent
            # sections while preserving the original parsed text.
            cdata_text = _strip_invalid_xml_chars(text).replace("]]>", "]]]]><![CDATA[>")
            result = result.replace(
                f">{placeholder}<",
                f"><![CDATA[{cdata_text}]]><",
            )
        return result

    def _escape_xml(self, text: str | None) -> str:
        """Escape special XML characters."""
        if text is None:
            return ""
        # XML special characters are handled by ElementTree automatically
        return _strip_invalid_xml_chars(text)

    def _add_element(
        self,
        parent: ET.Element,
        tag: str,
        text: str | None,
    ) -> ET.Element | None:
        """Add child element if text is not None/empty."""
        if text is not None:
            cleaned = _strip_invalid_xml_chars(str(text))
            if cleaned.strip():
                elem = ET.SubElement(parent, tag)
                elem.text = cleaned
                return elem
        return None

    def generate_tvshow_nfo(
        self,
        data: TVShowNFO,
        fields: Mapping[str, bool] | None = None,
    ) -> str:
        """
        Generate tvshow.nfo XML content.

        Args:
            data: TVShow NFO data.

        Returns:
            XML string for tvshow.nfo.
        """
        root = ET.Element("tvshow")

        # plot 和 outline 使用 CDATA
        cleaned_plot = _strip_invalid_xml_chars(data.plot) if data.plot else ""
        if self._field_enabled(fields, "plot") and cleaned_plot:
            plot_elem = ET.SubElement(root, "plot")
            plot_elem.text = cleaned_plot
        if self._field_enabled(fields, "outline") and cleaned_plot:
            outline_elem = ET.SubElement(root, "outline")
            outline_elem.text = cleaned_plot

        # lockdata
        self._add_element(root, "lockdata", "false")

        # dateadded
        self._add_element(root, "dateadded", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        # title
        if self._field_enabled(fields, "title"):
            self._add_element(root, "title", data.title)

        # originaltitle
        if self._field_enabled(fields, "originaltitle"):
            self._add_element(root, "originaltitle", data.original_title)

        # rating
        if self._field_enabled(fields, "rating") and data.rating is not None:
            self._add_element(root, "rating", f"{data.rating:.1f}")

        # year
        if self._field_enabled(fields, "year") and data.year is not None:
            self._add_element(root, "year", str(data.year))

        # sorttitle
        if self._field_enabled(fields, "sorttitle"):
            self._add_element(root, "sorttitle", data.sort_title or data.title)

        # tmdbid
        if self._field_enabled(fields, "tmdbid") and data.tmdb_id is not None:
            self._add_element(root, "tmdbid", str(data.tmdb_id))

        # premiered 和 releasedate
        if self._field_enabled(fields, "premiered") and data.premiered is not None:
            self._add_element(root, "premiered", data.premiered.isoformat())
            self._add_element(root, "releasedate", data.premiered.isoformat())

        # genres
        if self._field_enabled(fields, "genre"):
            for genre in data.genres:
                self._add_element(root, "genre", genre)

        # uniqueid
        if self._field_enabled(fields, "tmdbid") and data.tmdb_id is not None:
            uniqueid = ET.SubElement(root, "uniqueid", type="tmdb")
            uniqueid.text = str(data.tmdb_id)

        # episodeguide
        if self._field_enabled(fields, "tmdbid") and data.tmdb_id is not None:
            self._add_element(root, "episodeguide", json.dumps({"tmdb": str(data.tmdb_id)}))

        # season 和 episode 固定为 -1
        self._add_element(root, "season", "-1")
        self._add_element(root, "episode", "-1")

        # displayorder
        self._add_element(root, "displayorder", "aired")

        # status
        if self._field_enabled(fields, "status"):
            self._add_element(root, "status", data.status)

        return self._prettify_with_cdata(root)

    def generate_season_nfo(
        self,
        data: SeasonNFO,
        fields: Mapping[str, bool] | None = None,
    ) -> str:
        """
        Generate season.nfo XML content.

        Args:
            data: Season NFO data.

        Returns:
            XML string for season.nfo.
        """
        root = ET.Element("season")

        # plot 和 outline（可为空）
        if self._field_enabled(fields, "plot"):
            plot_elem = ET.SubElement(root, "plot")
            plot_elem.text = data.plot or ""
            outline_elem = ET.SubElement(root, "outline")
            outline_elem.text = data.plot or ""

        # lockdata
        self._add_element(root, "lockdata", "false")

        # dateadded
        self._add_element(root, "dateadded", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        # title
        if self._field_enabled(fields, "title"):
            self._add_element(root, "title", data.title or f"Season {data.season_number}")

        # year
        if self._field_enabled(fields, "year") and data.premiered:
            self._add_element(root, "year", str(data.premiered.year))

        # sorttitle
        if self._field_enabled(fields, "title"):
            self._add_element(root, "sorttitle", data.title or f"Season {data.season_number}")

        # premiered 和 releasedate
        if self._field_enabled(fields, "premiered") and data.premiered is not None:
            self._add_element(root, "premiered", data.premiered.isoformat())
            self._add_element(root, "releasedate", data.premiered.isoformat())

        # seasonnumber
        if self._field_enabled(fields, "seasonnumber"):
            self._add_element(root, "seasonnumber", str(data.season_number))

        return self._prettify(root)

    def generate_episode_nfo(
        self,
        data: EpisodeNFO,
        fields: Mapping[str, bool] | None = None,
    ) -> str:
        """
        Generate episode.nfo XML content.

        Args:
            data: Episode NFO data.

        Returns:
            XML string for episode.nfo.
        """
        root = ET.Element("episodedetails")

        if self._field_enabled(fields, "title"):
            self._add_element(root, "title", data.title)
        if self._field_enabled(fields, "season"):
            self._add_element(root, "season", str(data.season))
        if self._field_enabled(fields, "episode"):
            self._add_element(root, "episode", str(data.episode))
        if self._field_enabled(fields, "plot"):
            self._add_element(root, "plot", data.plot)

        if self._field_enabled(fields, "aired") and data.aired is not None:
            self._add_element(root, "aired", data.aired.isoformat())

        if self._field_enabled(fields, "rating") and data.rating is not None:
            self._add_element(root, "rating", f"{data.rating:.1f}")

        return self._prettify(root)

    # Conversion methods from TMDB models

    def tvshow_from_tmdb(self, series: TMDBSeries) -> TVShowNFO:
        """
        Convert TMDB series to TVShowNFO.

        Args:
            series: TMDB series data.

        Returns:
            TVShowNFO data model.
        """
        year = None
        if series.first_air_date:
            year = series.first_air_date.year

        return TVShowNFO(
            title=series.name,
            original_title=series.original_name,
            sort_title=series.name,
            rating=series.vote_average,
            year=year,
            plot=series.overview,
            tmdb_id=series.id,
            genres=series.genres,
            premiered=series.first_air_date,
            status=series.status,
        )

    def season_from_tmdb(self, season: TMDBSeason) -> SeasonNFO:
        """
        Convert TMDB season to SeasonNFO.

        Args:
            season: TMDB season data.

        Returns:
            SeasonNFO data model.
        """
        return SeasonNFO(
            season_number=season.season_number,
            title=season.name,
            plot=season.overview,
            premiered=season.air_date,
        )

    def episode_from_tmdb(
        self,
        episode: TMDBEpisode,
        season_number: int,
    ) -> EpisodeNFO:
        """
        Convert TMDB episode to EpisodeNFO.

        Args:
            episode: TMDB episode data.
            season_number: Season number for this episode.

        Returns:
            EpisodeNFO data model.
        """
        return EpisodeNFO(
            title=episode.name,
            season=season_number,
            episode=episode.episode_number,
            plot=episode.overview,
            aired=episode.air_date,
            rating=episode.vote_average,
        )
