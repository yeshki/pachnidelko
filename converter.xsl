<?xml version="1.0" encoding="UTF-8"?>
<!-- euroland.pl — IOF -> RSS (Google Shopping) dla Doofinder -->
<xsl:stylesheet version="1.0"
  xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
  xmlns:g="http://base.google.com/ns/1.0"
  exclude-result-prefixes="xsl">

  <xsl:output method="xml" encoding="UTF-8" indent="yes"/>
  <xsl:strip-space elements="*"/>

  <!-- Klucz do wykrywania zduplikowanych SKU (produkt + zestaw o tym samym kodzie) -->
  <xsl:key name="bysku"
    match="*[local-name()='product'][@id][normalize-space(@code_on_card) != '']"
    use="normalize-space(@code_on_card)"/>

  <xsl:template match="/">
    <rss version="2.0">
      <channel>
        <title>euroland.pl</title>
        <link>https://euroland.pl</link>
        <description>euroland.pl - Doofinder feed</description>

        <xsl:comment>
          <xsl:text> products=</xsl:text>
          <xsl:value-of select="count(//*[local-name()='product' and @id])"/>
          <xsl:text> with_sku=</xsl:text>
          <xsl:value-of select="count(//*[local-name()='product' and @id and normalize-space(@code_on_card) != ''])"/>
          <xsl:text> </xsl:text>
        </xsl:comment>

        <xsl:apply-templates
          select="//*[local-name()='product' and @id and normalize-space(@code_on_card) != '']"
          mode="product"/>
      </channel>
    </rss>
  </xsl:template>

  <xsl:template match="*" mode="product">

    <xsl:variable name="sku" select="normalize-space(@code_on_card)"/>
    <xsl:variable name="description" select="*[local-name()='description']"/>
    <xsl:variable name="sizes" select="*[local-name()='sizes']/*[local-name()='size']"/>
    <xsl:variable name="images"
      select="*[local-name()='images']/*[local-name()='large']/*[local-name()='image'][normalize-space(@url) != '']"/>
    <xsl:variable name="producer" select="normalize-space(*[local-name()='producer']/@name)"/>

    <xsl:variable name="currency">
      <xsl:choose>
        <xsl:when test="normalize-space(@currency) != ''"><xsl:value-of select="@currency"/></xsl:when>
        <xsl:when test="normalize-space(../@currency) != ''"><xsl:value-of select="../@currency"/></xsl:when>
        <xsl:otherwise>PLN</xsl:otherwise>
      </xsl:choose>
    </xsl:variable>

    <item>

      <!-- ID: SKU; przy duplikacie SKU kolejny produkt dostaje SKU-ID_PRODUKTU -->
      <g:id>
        <xsl:choose>
          <xsl:when test="generate-id(.) = generate-id(key('bysku', $sku)[1])">
            <xsl:value-of select="$sku"/>
          </xsl:when>
          <xsl:otherwise>
            <xsl:value-of select="$sku"/>
            <xsl:text>-</xsl:text>
            <xsl:value-of select="@id"/>
          </xsl:otherwise>
        </xsl:choose>
      </g:id>

      <g:mpn><xsl:value-of select="$sku"/></g:mpn>

      <g:title><xsl:value-of select="$description/*[local-name()='name'][1]"/></g:title>

      <g:link><xsl:value-of select="*[local-name()='card']/@url"/></g:link>

      <xsl:if test="$images">
        <g:image_link><xsl:value-of select="$images[1]/@url"/></g:image_link>
      </xsl:if>

      <xsl:for-each select="$images[position() &gt; 1 and position() &lt;= 4]">
        <g:additional_image_link><xsl:value-of select="@url"/></g:additional_image_link>
      </xsl:for-each>

      <g:description>
        <xsl:choose>
          <xsl:when test="normalize-space($description/*[local-name()='long_desc'][1]) != ''">
            <xsl:value-of select="$description/*[local-name()='long_desc'][1]"/>
          </xsl:when>
          <xsl:otherwise>
            <xsl:value-of select="$description/*[local-name()='short_desc'][1]"/>
          </xsl:otherwise>
        </xsl:choose>
      </g:description>

      <xsl:if test="normalize-space(*[local-name()='price']/@gross) != ''">
        <g:price>
          <xsl:value-of select="*[local-name()='price']/@gross"/>
          <xsl:text> </xsl:text>
          <xsl:value-of select="$currency"/>
        </g:price>
      </xsl:if>

      <g:availability>
        <xsl:choose>
          <xsl:when test="
            $sizes[@available='in_stock']
            or @*[local-name()='available']='yes'
            or $sizes/*[local-name()='stock'][number(@quantity) &gt; 0 or number(@quantity) = -1]">
            <xsl:text>in stock</xsl:text>
          </xsl:when>
          <xsl:otherwise>
            <xsl:text>out of stock</xsl:text>
          </xsl:otherwise>
        </xsl:choose>
      </g:availability>

      <xsl:if test="$producer != '' and $producer != 'marka niezdefiniowana'">
        <g:brand><xsl:value-of select="$producer"/></g:brand>
      </xsl:if>

      <xsl:if test="normalize-space(*[local-name()='category']/@name) != ''">
        <g:product_type>
          <xsl:value-of select="translate(*[local-name()='category']/@name, '/', '&gt;')"/>
        </g:product_type>
      </xsl:if>

      <g:condition>new</g:condition>

    </item>
  </xsl:template>

</xsl:stylesheet>
